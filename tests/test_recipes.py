"""The examples in ``docs/guide/recipes.md``, run as they stand there against invented accounts."""

from __future__ import annotations

import contextlib
import csv
import functools
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from socialreaper import Bluesky, Client, ForbiddenError, Mastodon, Request, Response
from socialreaper.cli import main
from socialreaper.testing import MockTransport, instant, json_response

PAGE = Path(__file__).parents[1] / "docs" / "guide" / "recipes.md"
NAMES, DAILY = "Names or ids from a file", "A job that runs every day"
SQLITE, NEW = "Items into SQLite", "Only what is new since the last run"

needs_sh = pytest.mark.skipif(os.name == "nt", reason="the example is for the shells of Unix")


def examples(heading: str, language: str) -> list[str]:
    section = PAGE.read_text(encoding="utf-8").partition(f"\n## {heading}\n")[2]
    return re.findall(
        rf"^```{language}\n(.*?)^```$", section.partition("\n## ")[0], re.MULTILINE | re.DOTALL
    )


def changed(code: str, old: str, new: str) -> str:
    assert code.count(old) == 1, old
    return code.replace(old, new)


def answer_from(
    monkeypatch: pytest.MonkeyPatch, cls: type[Client], answer: Callable[[Request], Response]
) -> MockTransport:
    """Have every client of ``cls`` get its answers from a function."""
    transport, real = MockTransport(answer), cls.__init__

    @functools.wraps(real)
    def init(self: Any, *args: Any, **options: Any) -> None:
        real(self, *args, **options, transport=transport)
        instant(self)

    monkeypatch.setattr(cls, "__init__", init)
    return transport


def run(code: str) -> dict[str, Any]:
    names: dict[str, Any] = {}
    try:
        exec(compile(code, PAGE.name, "exec", dont_inherit=True), names)  # noqa: S102
    finally:
        if "database" in names:
            names["database"].close()
    return names


def shell(
    script: str, *programs: tuple[str, str], statuses: list[int], **environment: str
) -> tuple[int, list[list[str]]]:
    """Run a script whose ``socialreaper`` only notes its arguments and exits with the next status.

    Returns the status of the script and the arguments of each command.
    """
    sh = shutil.which("sh")
    assert sh is not None
    directory = Path("bin").absolute()
    directory.mkdir(exist_ok=True)
    words, left = directory / "words", directory / "statuses"
    words.write_bytes(b"")
    left.write_text(" ".join(map(str, statuses)) + "\n", encoding="utf-8")
    note = (
        f'printf "%s\\0" "$@" >> "{words}"; printf "\\n" >> "{words}"\n'
        f'read -r status rest < "{left}"; echo "$rest" > "{left}"; exit "$status"'
    )
    for name, text in [("socialreaper", note), *programs]:
        (directory / name).write_text(f"#!/bin/sh\n{text}\n", encoding="utf-8")
        (directory / name).chmod(0o755)
    path = f"{directory}{os.pathsep}{os.environ['PATH']}"
    done = subprocess.run(  # noqa: S603 - the example, with the programs above
        [sh, "-c", script], env={"PATH": path, **environment}, capture_output=True, check=False
    )
    commands = words.read_text(encoding="utf-8").splitlines()
    return done.returncode, [one.split("\0")[:-1] for one in commands]


def command(words: list[str]) -> int:
    return main(words, stdout=io.StringIO(), stderr=io.StringIO())


def lines(path: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()]


@pytest.fixture(autouse=True)
def _in_an_empty_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)


# -- names or ids from a file ----------------------------------------------------


@pytest.fixture
def bluesky(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(request: Request) -> Response:
        if request.url.endswith("getProfiles"):
            return json_response({"profiles": [{"did": name} for name in request.params["actors"]]})
        posts = [{"post": {"uri": f"{request.params['actor']}/{n}"}} for n in range(5)]
        return json_response({"feed": posts})

    answer_from(monkeypatch, Bluesky, answer)


THREE_EACH = [f"{name}.example/{n}" for name in ("ann", "bob") for n in range(3)]


def uris() -> list[str]:
    return [item["post"]["uri"] for item in lines("posts.jsonl")]


@needs_sh
@pytest.mark.parametrize("text", ["ann.example\nbob.example\n", "\nann.example\n\nbob.example"])
def test_names_from_a_file_on_the_command_line(text, bluesky):
    Path("names.txt").write_text(text, encoding="utf-8")
    (script,) = examples(NAMES, "sh")
    status, (words,) = shell(script, statuses=[0])
    assert (status, command(words)) == (0, 0)
    assert uris() == THREE_EACH


def test_the_command_for_powershell_is_the_same():
    (script,) = examples(NAMES, "sh")
    (powershell,) = examples(NAMES, "powershell")
    setting, line = powershell.splitlines()
    assert setting == "$names = @(Get-Content names.txt)"
    assert changed(line, "@names", "$(cat names.txt)") == script.strip()


def test_names_from_a_file_in_python(bluesky):
    text = "\ufeffann.example\n\n  \n bob.example \n"
    Path("names.txt").write_text(text, encoding="utf-8")
    code, _ = examples(NAMES, "python")
    run(code)
    assert uris() == THREE_EACH

    Path("names.txt").write_text("Just Chatting\n-kJQP7kiw5Fk\n", encoding="utf-8")
    reading = code[code.index("with") : code.index("write_jsonl(")]
    assert run(reading)["names"] == ["Just Chatting", "-kJQP7kiw5Fk"]


def test_names_from_a_column_of_a_csv(bluesky):
    with open("accounts.csv", "w", encoding="utf-8-sig", newline="") as file:
        rows = [["handle", "note"], ["ann.example", "a, b"], ["", "no name"], [], ["bob.example"]]
        csv.writer(file).writerows(rows)
    code, from_csv = examples(NAMES, "python")
    reading = code[code.index("with") : code.index("write_jsonl(")]
    run(changed(code, reading, from_csv))
    assert uris() == THREE_EACH


# -- accounts on Mastodon --------------------------------------------------------


class Server:
    """Accounts whose statuses come newest first, 40 to a page.

    A status is a number, which is its id and the time when it was posted. One that is in
    the lists of two accounts is the same status, as a repost is on Bluesky.
    """

    def __init__(self) -> None:
        self.lists: dict[str, set[int]] = {}
        #: A status that comes at the top of every list and in its own place, as on Bluesky.
        #: Mastodon has one that is pinned in its own place alone.
        self.pinned: int | None = None
        #: How many more pages it gives before it refuses one.
        self.pages: int | None = None
        self.refused = 0
        #: A part of each status that changes, as its counts do.
        self.version = 1
        self.requests: list[Request] = []

    def post(self, name: str, *numbers: int) -> None:
        self.lists.setdefault(name, set()).update(numbers)

    def has(self) -> set[tuple[str, str]]:
        return {(name, str(number)) for name, numbers in self.lists.items() for number in numbers}

    def status(self, number: int) -> dict[str, Any]:
        posted = datetime.fromtimestamp(number, UTC).isoformat()
        url = f"https://example.com/{number}"
        return {"id": str(number), "created_at": posted, "url": url, "version": self.version}

    def answer(self, request: Request) -> Response:
        if request.url.endswith("/lookup"):
            name = request.params["acct"]
            return json_response({"id": name}, 200 if name in self.lists else 404)
        if self.pages == 0:
            self.refused += 1
            return json_response({"error": "This is not allowed"}, 403)
        if self.pages is not None:
            self.pages -= 1
        top = int(request.params.get("max_id", 10**12))
        numbers = sorted(self.lists[request.url.split("/")[-2]], reverse=True)
        below = [number for number in numbers if number < top]
        page = below[:40]
        following = f'<{request.url}?max_id={page[-1]}>; rel="next"' if below[40:] else None
        if "max_id" not in request.params and self.pinned is not None:
            page.insert(0, self.pinned)
        headers = {"Link": following} if following else {}
        return json_response([self.status(number) for number in page], headers=headers)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Server:
    server = Server()
    transport = answer_from(monkeypatch, Mastodon, lambda request: server.answer(request))
    server.requests = transport.requests
    return server


def rows(what: str = "list, id", more: str = "") -> list[Any]:
    with contextlib.closing(sqlite3.connect("mastodon.db")) as database:
        return database.execute(f"SELECT {what} FROM posts {more}").fetchall()  # noqa: S608


NOW = 1798761600  # 2027-01-01
HOUR, DAY = 3600, 86400


# -- a job that runs every day ---------------------------------------------------


@pytest.fixture
def day(server, monkeypatch) -> Callable[[int], list[int]]:
    """Run the line for cron at a time. Returns the status of the command for each account."""
    (script,), (line,) = examples(DAILY, "sh"), examples(DAILY, "text")
    times, _, cron = line.partition(" sh ")
    assert len(times.split()) == 5
    assert "%" not in cron
    home = Path.cwd()
    (home / "posts").mkdir()
    monkeypatch.chdir(home / "posts")
    Path("collect.sh").write_text(script, encoding="utf-8")
    for name in ("Mastodon", "MastodonEngineering"):
        Path(f"{name}.since").write_text("2026-12-01\n", encoding="utf-8")

    def day(now: int) -> list[int]:
        # Once to see the commands, which fail, and once with the status that each then has.
        programs = ("date", f'[ "$*" = +%s ] && echo {now}')
        before = [since("Mastodon"), since("MastodonEngineering")]
        _, commands = shell(f"sh {cron}", programs, statuses=[1, 1], HOME=str(home))
        assert [since("Mastodon"), since("MastodonEngineering")] == before
        statuses = [command(words) for words in commands]
        again = shell(f"sh {cron}", programs, statuses=statuses, HOME=str(home))
        assert again == (statuses[-1], commands)
        assert Path("errors.log").read_text(encoding="utf-8") == ""
        return statuses

    return day


def since(name: str) -> str:
    return Path(f"{name}.since").read_text(encoding="utf-8").strip()


def collected(name: str) -> list[str]:
    return [item["id"] for item in lines(f"{name}.jsonl")]


@needs_sh
def test_a_daily_job_loses_nothing_when_a_run_fails_or_a_day_is_missed(server, day):
    old = {NOW - 60 * DAY, NOW - 40 * DAY}
    server.post("Mastodon", *old, *range(NOW - 20 * DAY, NOW, DAY // 4))
    server.post("MastodonEngineering", NOW - DAY)
    assert day(NOW) == [0, 0]
    assert since("Mastodon") == since("MastodonEngineering") == str(NOW - HOUR)
    wanted = {str(number) for number in server.lists["Mastodon"] - old}
    assert set(collected("Mastodon")) == wanted

    # One has a date from before that run, which did not find it.
    server.post("Mastodon", NOW - 600, *range(NOW + 60, NOW + DAY, DAY // 90))
    engineering = server.lists.pop("MastodonEngineering")
    server.pages = 1
    assert day(NOW + DAY) == [1, 1]
    assert server.refused == 1
    assert since("Mastodon") == since("MastodonEngineering") == str(NOW - HOUR)

    server.pages, server.version = None, 2
    server.post("Mastodon", NOW + 2 * DAY)
    server.post("MastodonEngineering", *engineering, NOW + DAY // 2)
    assert day(NOW + 3 * DAY) == [0, 0]
    assert since("Mastodon") == str(NOW + 3 * DAY - HOUR)
    wanted = {str(number) for number in server.lists["Mastodon"] - old}
    found = collected("Mastodon")
    assert set(found) == wanted
    assert collected("MastodonEngineering") == [str(NOW - DAY), str(NOW + DAY // 2)]

    # The file goes into the database, and what it lacks is found later.
    code, loading = without_last_line(SQLITE), examples(SQLITE, "python")[1]
    run(code + loading)
    name = "Mastodon.jsonl"
    assert sorted(rows()) == sorted((name, id) for id in wanted)
    newest = str(max(server.lists["Mastodon"] - {NOW + 2 * DAY}))
    assert found.count(newest) == 2
    version = rows("json_extract(item, '$.version')", f"WHERE id = '{newest}'")
    assert version == [(2,)]
    run(only_new())
    assert set(rows()) == server.has() | {(name, id) for id in wanted}


# -- SQLite, and only what is new ------------------------------------------------


def without_last_line(heading: str) -> str:
    return "".join(examples(heading, "python")[0].splitlines(keepends=True)[:-1])


def only_new() -> str:
    """The recipe for what is new, in place of the last line of the one for SQLite."""
    return without_last_line(SQLITE) + examples(NEW, "python")[0]


def test_items_go_into_sqlite_and_newer_versions_replace_them(server):
    code, _ = examples(SQLITE, "python")
    server.post("Mastodon", *range(90))
    run(code)
    assert sorted(rows()) == sorted(server.has())

    server.version, server.pages = 2, 2
    with pytest.raises(ForbiddenError):
        run(code)
    assert set(rows("json_extract(item, '$.version')")) == {(1,)}
    server.pages = None
    run(code)
    assert sorted(rows()) == sorted(server.has())
    assert set(rows("json_extract(item, '$.version')")) == {(2,)}


def test_the_query_on_the_page_gives_an_item_in_two_lists_once(server):
    server.post("Mastodon", 1, 2, 3)
    server.post("MastodonEngineering", 2, 3, 4)
    run(only_new())
    assert len(rows()) == 6
    (query,) = re.findall(r"`(SELECT [^`]+)`", PAGE.read_text(encoding="utf-8"))
    with contextlib.closing(sqlite3.connect("mastodon.db")) as database:
        found = sorted(url for (url,) in database.execute(query))
    assert found == [f"https://example.com/{number}" for number in (1, 2, 3, 4)]


def test_another_script_can_write_while_a_list_is_read(server):
    code = only_new()
    server.post("Mastodon", *range(90))
    server.post("MastodonEngineering", 1)
    run(code)
    server.post("Mastodon", *range(100, 200))
    answer = server.answer

    def write(request: Request) -> Response:
        with contextlib.closing(sqlite3.connect("mastodon.db", timeout=0)) as database, database:
            database.execute("INSERT OR REPLACE INTO posts VALUES ('another', 1, '{}')")
        return answer(request)

    server.answer = write
    run(code)
    assert ("another", 1) in rows()


def missing(server: Server, later: str) -> set[str]:
    """The ids that are not in the table after a first run and some more with the code ``later``.

    Each list has a known item pinned to its top, and the two share many items.
    """
    one, other = "Mastodon", "MastodonEngineering"
    server.pinned = 2
    server.post(one, *range(130), *range(900, 1000))
    server.post(other, 2, *range(200, 400), *range(900, 1000))
    run(only_new())
    assert set(rows()) == server.has()

    # A run that stops partway, with items of each list below others that both have.
    shared = range(2000, 2120, 2)
    server.post(one, *range(1000, 1100), *shared)
    server.post(other, *range(1100, 1150), *shared)
    server.pages = 2
    with contextlib.suppress(ForbiddenError):
        run(later)
    server.pages = None
    server.post(one, *range(2200, 2210))
    run(later)

    # Two that come late, the first below 26 known items and the second below 30 more.
    server.post(one, 2089, 2029)
    server.post(other, 2300)
    run(later)
    return {id for _, id in server.has()} - {id for _, id in rows()}


def test_only_what_is_new_loses_nothing(server):
    code = only_new()
    assert missing(server, code) == set()
    assert server.refused == 1
    assert sorted(rows()) == sorted(server.has())
    before = len(server.requests)
    run(code)
    lists = [one for one in server.requests[before:] if one.url.endswith("/statuses")]
    assert len(lists) == 2
    assert sorted(rows()) == sorted(server.has())


EVERY_LIST = ('SELECT id FROM posts WHERE list = ?", (name,)', 'SELECT id FROM posts"')


@pytest.mark.parametrize(
    "changes",
    [
        [("sum(latest) < 40", "sum(latest) < 1")],
        [("deque(maxlen=40)", "deque()")],
        [EVERY_LIST],
        [(".statuses()", ".statuses(limit=50)")],
        [
            ('name in ["Mastodon", "MastodonEngineering"]', 'name in ["both"]'),
            ("account(name)", 'accounts(["Mastodon", "MastodonEngineering"])'),
        ],
    ],
    ids=[
        "the first known item",
        "known items that are not in a row",
        "known items of the other list",
        "a limit",
        "accounts in one query",
    ],
)
def test_what_would_lose_items(changes, server):
    code = only_new()
    for old, new in changes:
        code = changed(code, old, new)
    assert missing(server, code) != set()


def test_items_of_another_list_are_not_known_on_the_first_run(server):
    server.post("Mastodon", *range(900, 1000))
    server.post("MastodonEngineering", *range(1000))
    run(changed(only_new(), *EVERY_LIST))
    assert set(rows()) != server.has()
    Path("mastodon.db").unlink()
    run(only_new())
    assert sorted(rows()) == sorted(server.has())


def test_a_long_first_run_with_a_checkpoint_file(server):
    server.post("Mastodon", *range(130))
    server.post("MastodonEngineering", 1)
    first = "mastodon --instance-url https://mastodon.social account Mastodon statuses"
    words = [*first.split(), "-o", "Mastodon.jsonl", "--checkpoint", "Mastodon.state"]
    server.pages = 2
    assert command(words) == 1
    assert len(collected("Mastodon")) == 80
    server.pages = None
    server.post("Mastodon", 200, 201)
    assert command(words) == 0
    loading = changed(examples(SQLITE, "python")[1], 'save("Mastodon.jsonl"', 'save("Mastodon"')
    run(without_last_line(SQLITE) + loading)
    assert len(rows()) == 130
    run(only_new())
    assert sorted(rows()) == sorted(server.has())
