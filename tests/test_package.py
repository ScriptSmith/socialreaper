"""Checks that hold for the package as a whole and for every platform."""

from __future__ import annotations

import inspect
import io
import json
import re
import shlex
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Literal, get_args, get_origin
from urllib.parse import urlsplit

import pytest

import socialreaper
from socialreaper import Client, Query, cli, credentials
from socialreaper.exceptions import _CredentialsError
from socialreaper.platforms import all_platforms
from socialreaper.util import Order

ROOT = Path(__file__).parent.parent
PLATFORMS = all_platforms()
ENV_EXAMPLE = (ROOT / ".env.example").read_text(encoding="utf-8")
HANDWRITTEN = ROOT / "tests" / "handwritten"

#: Arguments that 2.0.0b1 had for the ends of a date range, now since and until.
OLD_DATE_NAMES = {
    "after",
    "before",
    "end_time",
    "ended_at",
    "fromdate",
    "published_after",
    "published_before",
    "start_time",
    "started_at",
    "todate",
}


#: Arguments that 2.0.0b1 had for what a list is sorted by, now sort, and for
#: the direction, now order.
OLD_SORT_NAMES = {"direction", "newest_first", "sort_order"}


def public_steps(cls: type) -> dict[str, object]:
    hidden = set(dir(Client)) | set(dir(Query))
    return {
        name: member
        for name, member in vars(cls).items()
        if not name.startswith("_") and name not in hidden and inspect.isfunction(member)
    }


def choices(annotation: object) -> tuple[str, ...]:
    """The values of a ``Literal``, also of one that can be ``None`` as well."""
    if get_origin(annotation) is Literal:
        return get_args(annotation)
    return next(
        (get_args(kind) for kind in get_args(annotation) if get_origin(kind) is Literal), ()
    )


def query_classes(module: object) -> list[type]:
    return [
        value
        for value in vars(module).values()
        if isinstance(value, type)
        and issubclass(value, Query)
        and value.__module__ == getattr(module, "__name__", None)
    ]


def test_every_platform_is_exported_from_the_package():
    exported = {
        getattr(socialreaper, name).name
        for name in socialreaper.__all__
        if isinstance(getattr(socialreaper, name), type)
        and issubclass(getattr(socialreaper, name), Client)
        and getattr(socialreaper, name) is not Client
    }
    assert exported == set(PLATFORMS)


def test_importing_the_package_loads_no_platform():
    import subprocess
    import sys

    code = "import sys, socialreaper; print(any('.platforms.' in m for m in sys.modules))"
    result = subprocess.run(  # noqa: S603 - runs this interpreter
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"


@pytest.mark.parametrize("name", list(PLATFORMS))
def test_platform_has_tests_docs_and_credentials_documented(name):
    cls = PLATFORMS[name]
    assert cls.title
    # A client for software that anyone can host takes its address instead.
    assert cls.base_url.startswith("https://") or "instance_url" in cls.env
    assert (ROOT / "tests" / f"test_{name}.py").is_file()
    assert (ROOT / "docs" / "platforms" / f"{name}.md").is_file()
    assert f"]({name}.md)" in (ROOT / "docs" / "platforms" / "index.md").read_text()
    for field in cls.env:
        variable = credentials.env_name(name, field)
        assert re.search(rf"^(# )?{variable}=", ENV_EXAMPLE, re.MULTILINE), (
            f"{variable} not in .env.example"
        )


@pytest.mark.parametrize("name", list(PLATFORMS))
def test_no_setting_or_step_option_has_a_run_wide_name(name):
    # The command line reads the run-wide option wherever it is on the line.
    taken = {option.lstrip("-") for names, _, _ in cli.OPTIONS for option in names}
    cls = PLATFORMS[name]
    used = {f"{name} --{cli._command(p.name)}" for p in cli._settings_of(cls)}
    for owner in (cls, *query_classes(inspect.getmodule(cls))):
        for step, method in public_steps(owner).items():
            used |= {f"{step} --{cli._command(p)}" for p in inspect.signature(method).parameters}
    assert {option for option in used if option.split(" --")[1] in taken} == set()


def help_pages() -> dict[str, list[str]]:
    """Every page of the command's help for the built-in platforms."""
    pages = {"": cli._general_help(PLATFORMS)}
    for name, cls in PLATFORMS.items():
        pages[name] = cli._platform_help(cls)
        for command in cli._ENDPOINT_HELP:
            pages[f"{name} {command}"] = cli._endpoint_help(cls, command)
        for owner in (cls, *query_classes(inspect.getmodule(cls))):
            blank = object.__new__(owner)
            for step in public_steps(owner):
                method = getattr(blank, step)
                pages[f"{name} {owner.__name__}.{step}"] = cli._method_help(step, method)
    return pages


def test_no_line_of_help_is_too_long():
    pages = help_pages()
    assert len(pages) > 250
    for page, lines in pages.items():
        assert [line for line in lines if len(line) > cli.WIDTH] == [], page


#: Steps whose endpoint is GraphQL, which has no parameters.
WITHOUT_PARAMS = {"GitHub.graphql", "Repos.discussions"}


@pytest.mark.parametrize("name", PLATFORMS)
def test_every_step_takes_the_parameters_of_the_api_as_a_dictionary(name):
    cls = PLATFORMS[name]
    for owner in (cls, *query_classes(inspect.getmodule(cls))):
        for step in (getattr(owner, name) for name in cli._step_names(owner)):
            parameters = inspect.signature(step).parameters
            assert all(p.kind != p.VAR_KEYWORD for p in parameters.values()), step
            if step.__qualname__ not in WITHOUT_PARAMS:
                params = parameters["params"]
                assert (params.kind, params.default) == (params.KEYWORD_ONLY, {}), step


@pytest.mark.parametrize("name", PLATFORMS)
def test_every_argument_has_a_description(name):
    cls = PLATFORMS[name]
    described = {cls: cli._settings_of(cls)}
    for owner in (cls, *query_classes(inspect.getmodule(cls))):
        for step in cli._step_names(owner):
            method = getattr(owner, step)
            _, *parameters = inspect.signature(method).parameters.values()
            described[method] = [p for p in parameters if p.name != "params"]
    missing = {
        f"{target.__qualname__} {parameter.name}"
        for target, parameters in described.items()
        for parameter in parameters
        if not cli._param_docs(target).get(parameter.name)
    }
    assert missing == set()


def test_help_has_no_python_in_it():
    # None is a value that the command takes, as in --limit None.
    python = re.compile(r"\b(True|False|self|kwargs)\b|\w=[\"']|\bPass \w|``|:\w+:`|>>>")
    for page, lines in help_pages().items():
        assert [line for line in lines if python.search(line)] == [], page


@pytest.mark.parametrize("name", PLATFORMS)
def test_help_of_a_platform_has_a_command_that_works_and_a_page_that_exists(name):
    cls = PLATFORMS[name]
    out = "\n".join(cli._platform_help(cls))
    example = cli._example(cls)
    assert example is not None
    assert f"\nexample:\n  {example}\n" in out
    program, platform, *words = shlex.split(example)
    assert (program, platform) == ("socialreaper", name)
    with pytest.raises(cli._Help) as shown:
        cli._build(object.__new__(cls), cli._Words(words), io.StringIO(), dry=True)
    assert isinstance(shown.value.target, Query)
    assert f"https://socialreaper.readthedocs.io/en/latest/platforms/{name}.html" in out
    assert (ROOT / "docs" / "platforms" / f"{name}.md").is_file()


def test_steps_that_take_several_values_take_them_as_words():
    several = set()
    for name, cls in PLATFORMS.items():
        module = inspect.getmodule(cls)
        for owner in (cls, *query_classes(module)):
            for step, method in public_steps(owner).items():
                signature = inspect.signature(method)
                parameters = list(signature.parameters.values())[1:]
                positional = [
                    p for p in parameters if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
                ]
                if not positional:
                    continue
                calls = []

                def record(*args, calls=calls, **kwargs):
                    calls.append((args, kwargs))

                record.__module__ = method.__module__
                record.__signature__ = signature.replace(parameters=parameters)  # ty: ignore[unresolved-attribute]
                words = [str(number) for number in range(len(positional) + 2)]
                for place, parameter in enumerate(positional):
                    argument = cli._Parameter.of(parameter, module)
                    if argument.takes_object:
                        words[place] = "{}"
                    words[place] = next(iter(argument.choices), words[place])
                line, last = cli._Words(words), positional[-1]
                kinds = eval(last.annotation, vars(module))  # noqa: S307 - the platform's own code
                if any(get_origin(kind) is Iterable for kind in get_args(kinds)):
                    several.add(f"{name} {step}")
                    cli._call_step(step, record, line)
                    [(args, kwargs)] = calls
                    assert (args[-1], kwargs) == (words[-3:], {}), step
                    usage = cli._method_help(step, record)[0]
                    assert f"{last.name.upper()} ..." in usage, step
                else:
                    with pytest.raises(cli.UsageError, match="has no place for"):
                        cli._call_step(step, record, line)
    assert several >= {
        "bluesky posts",
        "bluesky profiles",
        "facebook insights",
        "facebook pages",
        "github orgs",
        "github repos",
        "github users",
        "hackernews items",
        "hackernews users",
        "kick categories",
        "kick channels",
        "kick users",
        "mastodon accounts",
        "stackexchange answers",
        "stackexchange questions",
        "stackexchange users",
        "threads profiles",
        "tumblr blogs",
        "twitch clips",
        "twitch games",
        "twitch users",
        "twitch videos",
        "x posts",
        "x users",
        "youtube channels",
        "youtube videos",
    }


def test_what_a_step_starts_from_is_given_by_position_only():
    # So that its name can change. A search keeps the name of its text.
    named = set()
    for name, cls in PLATFORMS.items():
        for step, method in public_steps(cls).items():
            first = list(inspect.signature(method).parameters.values())[1:2]
            if any(p.kind == p.POSITIONAL_OR_KEYWORD and p.name != "query" for p in first):
                named.add(f"{name} {step}({first[0].name})")
    assert named == {
        "pinterest trending_keywords(region)",
        "stackexchange similar(title)",
        # These can be given an id or another name by keyword instead.
        "kick categories(name)",
        "kick channel(slug)",
        "kick channels(slugs)",
        "mastodon account(account)",
        "mastodon accounts(accounts)",
        "twitch game(name)",
        "twitch games(names)",
        "twitch team(name)",
        "twitch user(login)",
        "twitch users(logins)",
        "x user(username)",
        "x users(usernames)",
        "youtube channel(channel)",
        "youtube channels(channels)",
    }


@pytest.mark.parametrize("name", list(PLATFORMS))
def test_date_ranges_are_called_since_and_until(name):
    cls = PLATFORMS[name]
    used = {
        f"{owner.__name__}.{step}({parameter}=)"
        for owner in (cls, *query_classes(inspect.getmodule(cls)))
        for step, method in public_steps(owner).items()
        for parameter in inspect.signature(method).parameters
        if parameter in OLD_DATE_NAMES
    }
    # Where a list starts, not one end of a range.
    allowed = {"Users.schedule(start_time=)"} if name == "twitch" else set()
    assert used == allowed


@pytest.mark.parametrize("name", list(PLATFORMS))
def test_sort_is_the_key_and_order_the_direction(name):
    cls = PLATFORMS[name]
    for owner in (cls, *query_classes(inspect.getmodule(cls))):
        for step, method in public_steps(owner).items():
            where = f"{owner.__name__}.{step}"
            parameters = inspect.signature(method).parameters
            assert parameters.keys().isdisjoint(OLD_SORT_NAMES), where
            if "order" in parameters:
                assert parameters["order"].default in ("asc", "desc", None), where
            if "sort" in parameters:
                assert parameters["sort"].default not in ("asc", "desc"), where


@pytest.mark.parametrize("name", list(PLATFORMS))
def test_fixed_choices_are_types_and_the_docstring_names_them(name):
    cls = PLATFORMS[name]
    module = inspect.getmodule(cls)
    for owner in (cls, *query_classes(module)):
        for step, method in public_steps(owner).items():
            docs = cli._param_docs(method)
            for parameter in inspect.signature(method).parameters.values():
                where = f"{owner.__name__}.{step}({parameter.name}=)"
                if parameter.name == "self":
                    continue
                kind = eval(parameter.annotation, vars(module))  # noqa: S307 - the platform's own code
                values = choices(kind)
                if parameter.name in ("sort", "order"):
                    assert values, where
                if parameter.name == "order":
                    assert set(get_args(Order)) <= set(values), where
                if values:
                    assert parameter.default in (*values, None), where
                    # The command line has the same values, also those that look like something else.
                    argument = cli._Parameter.of(parameter, module)
                    assert argument.fixed, where
                    assert argument.choices == {v: v for v in values}, where
                    assert [argument.convert(v) for v in values] == list(values)
                    named = re.split(r"[^\w+-]+", docs.get(parameter.name, " ".join(values)))
                    assert set(values) <= set(named), where


def test_a_type_checker_catches_a_value_that_is_not_a_choice(tmp_path):
    import subprocess
    import sys

    script = tmp_path / "script.py"
    script.write_text(
        "from socialreaper import GitHub, Threads, YouTube\n"
        "repo = GitHub().repo('python/cpython')\n"
        "repo.issues(state='closed', sort='comments', order='asc')\n"
        "YouTube('a-key').search('tea', type='video,channel', video_caption=None)\n"
        "repo.issues(state='opne')\n"
        "Threads('a-token').me().posts().replies(order='newest')\n"
        "YouTube('a-key').search('tea', video_duration='shrot')\n",
        encoding="utf-8",
    )
    command = [sys.executable, "-m", "ty", "check", "--output-format", "concise"]
    result = subprocess.run(  # noqa: S603 - runs this interpreter
        [*command, "--project", str(ROOT), str(script)], capture_output=True, text=True, check=False
    )
    found = re.findall(r"script\.py:(\d+):\d+: error\[([\w-]+)\]", result.stdout)
    assert found == [(line, "invalid-argument-type") for line in ("5", "6", "7")], result.stdout


def test_only_bluesky_has_threads_as_nested_objects():
    # Elsewhere replies() is the direct answers and conversation() the whole tree as a list.
    named = {
        f"{name} {owner.__name__}.{step}"
        for name, cls in PLATFORMS.items()
        for owner in query_classes(inspect.getmodule(cls))
        for step, method in public_steps(owner).items()
        if step in ("conversation", "thread")
        or (step == "replies" and "direct" in inspect.signature(method).parameters)
    }
    assert named == {
        "bluesky Posts.thread",
        "hackernews Items.conversation",
        "mastodon Statuses.conversation",
        "threads Posts.conversation",
    }


@pytest.mark.parametrize("name", list(PLATFORMS))
def test_platform_methods_are_documented_and_typed(name):
    cls = PLATFORMS[name]
    module = inspect.getmodule(cls)
    assert inspect.getdoc(module), f"{name} module has no docstring"
    assert inspect.getdoc(cls), f"{cls.__name__} has no docstring"
    for owner in [cls, *query_classes(module)]:
        for step, method in public_steps(owner).items():
            where = f"{owner.__name__}.{step}"
            assert inspect.getdoc(method), f"{where} has no docstring"
            annotation = inspect.signature(method).return_annotation
            assert annotation is not inspect.Signature.empty, f"{where} has no return annotation"


@pytest.mark.parametrize("name", list(PLATFORMS))
def test_constructor_arguments_match_the_environment(name):
    cls = PLATFORMS[name]
    parameters = inspect.signature(cls.__init__).parameters
    for field in cls.env:
        assert field in parameters, f"{name}: env field {field!r} is not a constructor argument"


@pytest.mark.parametrize("name", list(PLATFORMS))
def test_cassettes_hold_no_credentials(name):
    pattern = re.compile(
        r"(?i)(bearer\s+[a-z0-9._~+/-]{12,}|\"(access_token|client_secret|api_key|key|token|password)\"\s*:\s*\"(?!REDACTED\")[^\"]{8,}\")"
    )
    # Recordings stay local, so this checks whatever this machine has.
    recordings = (ROOT / "tests" / "cassettes" / name).glob("*.json")
    for path in sorted([*recordings, *(HANDWRITTEN / name).glob("*.json")]):
        text = path.read_text(encoding="utf-8")
        match = pattern.search(text)
        assert match is None, f"{path.name}: {match.group(0)[:40] if match else ''}"
        assert len(text) < 120_000, f"{path.name} is {len(text)} bytes; record fewer items"


def signs_of_a_recording(cassette: dict[str, Any]) -> set[str]:
    """What a cassette holds that a real answer has, or that recording leaves behind."""
    found = {key for key in cassette if key not in ("interactions", "note", "version")}
    if not cassette.get("note", "").startswith("Written by hand"):
        found.add("no note that says it was written by hand")
    answers = json.dumps([each["response"] for each in cassette["interactions"]])
    # Stand-ins from an Anonymiser, and the id that Meta gives each error.
    found |= set(re.findall(r"/anonymised/|\bPerson [0-9a-f]{4}\b|\buser[0-9a-f]{6}\b", answers))
    found |= set(re.findall(r"fbtrace_id", answers))
    # Real items link to pages and pictures. Invented ones link to example.com.
    api = {urlsplit(each["request"]["url"]).hostname for each in cassette["interactions"]}
    links = {urlsplit(link).hostname for link in re.findall(r"https?://[^\s\"\\<>]+", answers)}
    return found | {str(host) for host in links - api - {"example.com"}}


def test_committed_cassettes_are_written_by_hand():
    paths = [path for path in HANDWRITTEN.rglob("*") if path.is_file()]
    assert paths
    signs = {
        path.relative_to(HANDWRITTEN).as_posix(): signs_of_a_recording(
            json.loads(path.read_text(encoding="utf-8"))
        )
        for path in paths
    }
    assert {name: found for name, found in signs.items() if found} == {}


def test_git_ignores_recordings():
    import shutil
    import subprocess

    assert "tests/cassettes/" in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        return

    def run(*arguments: str) -> str:
        return subprocess.run(  # noqa: S603 - git, with arguments from below
            [git, "-C", str(ROOT), *arguments], capture_output=True, text=True, check=False
        ).stdout

    new = ("tests/cassettes/x/test_new.json", "tests/handwritten/x/test_new.json")
    assert run("check-ignore", "--no-index", *new).splitlines() == [new[0]]
    assert run("ls-files", "tests/cassettes") == ""


def test_missing_credentials_are_told_apart_from_wrong_arguments():
    refused = set()
    for name, cls in PLATFORMS.items():
        try:
            cls.from_env(environ={})
        except _CredentialsError:
            refused.add(name)
    assert refused == set(PLATFORMS) - {"bluesky", "github", "hackernews", "stackexchange"}


def test_the_command_line_lists_every_platform(capsys):
    from socialreaper.cli import main

    assert main(["platforms"]) == 0
    listed = [line.split()[0] for line in capsys.readouterr().out.splitlines()]
    assert listed == list(PLATFORMS)
