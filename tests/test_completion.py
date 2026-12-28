"""What Tab completes in a shell: the candidates, and the scripts that ask for them."""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import select
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from socialreaper import Client, cli
from socialreaper.cli import main
from socialreaper.platforms import BUILT_IN, all_platforms, one_platform

ROOT = Path(__file__).parent.parent

#: A platform with values that a shell cannot take as they are.
SHAPES = '''
from typing import Any, Literal

from socialreaper import Client, Query

print("loading")

class Shapes(Query[dict[str, Any]]):
    def sides(self, *, limit: int | None = None) -> "Shapes":
        """The sides of each shape."""
        raise AssertionError("called")

class ShapesClient(Client):
    name = "shapes"
    title = "Shapes: all of them"
    base_url = "https://shapes.example/"
    env = ("key",)

    def __init__(self, key: str, *, unit: Literal["cm", "inch"] = "cm", **options: Any) -> None:
        raise AssertionError("called")

    def draw(
        self,
        shape: Literal["at://did:plc:abc", "two words", "it's", "$HOME", "round"],
        *,
        fill: Literal["dark red", "a:b"] | None = None,
        loud: bool = True,
        limit: int | None = None,
    ) -> Shapes:
        """Draw: a shape."""
        raise AssertionError("called")
'''


@pytest.fixture(autouse=True)
def _nothing_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(cli.PLATFORMS_VARIABLE, raising=False)


@pytest.fixture
def shapes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    (tmp_path / "shapes_tab.py").write_text(SHAPES)
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(tmp_path)
    yield "shapes_tab"
    sys.modules.pop("shapes_tab", None)


def ask(line: str, platforms: dict[str, type[Client]] | None = None) -> list[str] | None:
    """The candidates that start with the last word of ``line``, or None for names of files."""
    *before, word = line.split(" ")
    found = cli._candidates(before, word, platforms)
    return None if found is None else [text for text, _ in found if text.startswith(word)]


@pytest.mark.parametrize(
    ("line", "candidates"),
    [
        ("tw", ["twitch"]),
        ("comp", ["completion"]),
        ("help twit", ["twitch"]),
        ("-q -o x.csv twit", ["twitch"]),
        ("completion ", ["bash", "zsh", "fish"]),
        ("completion bash f", []),
        ("twitch us", ["user", "users"]),
        ("TWITCH us", ["user", "users"]),
        ("twitch --client-i", ["--client-id"]),
        ("twitch --client-id abc --client-", ["--client-id", "--client-secret"]),
        ("twitch --client-id ", []),
        ("twitch help us", ["user", "users"]),
        ("twitch fe", ["fetch"]),
        ("twitch op", []),
        ("github op", ["operations"]),
        ("twitch user twitchdev vi", ["videos"]),
        ("twitch user twitchdev -o x.csv --total nope vi", ["videos"]),
        ("twitch user twitchdev videos --so", ["--sort"]),
        ("twitch user twitchdev videos --sort ", ["time", "trending", "views"]),
        ("twitch user twitchdev videos --sort=v", ["--sort=views"]),
        ("twitch user twitchdev videos --sort time --so", []),
        ("twitch user twitchdev videos --limit ", []),
        ("twitch user twitchdev videos --limit=", []),
        ("twitch user twitchdev videos --nope vi", []),
        ("twitch user -- ", []),
        ("--fo", ["--format"]),
        ("-f ", ["jsonl", "json", "csv"]),
        ("--format=c", ["--format=csv"]),
        ("--format=json --fo", []),
        ("twitch user twitchdev --colo", ["--color"]),
        ("twitch top-games --color ", ["auto", "always", "never"]),
        ("-o ", None),
        ("--output=x", None),
        ("twitch top-games --checkpoint ", None),
        ("--env-file ", None),
        ("--load ", []),
        ("--total ", []),
        ("twitch paginate --li", ["--limit"]),
        ("twitch paginate x --page", []),
        ("twitch fetch x --total", []),
        ("twitch fetch x --out", ["--output"]),
        ("twitch user twitchdev videos --com", ["--common"]),
        ("twitch user twitchdev videos --common --com", []),
        ("twitch paginate x --com", []),
        ("twitch fetch x --com", []),
        ("github call x --com", []),
        ("github operations --com", []),
        ("twitch top-games -P ", []),
        ("reddit ", []),
        ("reddit --", []),
    ],
)
def test_candidates(line, candidates):
    assert ask(line) == candidates


def test_a_step_is_not_offered_where_it_would_be_the_words_to_search_for():
    assert ask("youtube search ") == []
    assert ask("youtube search cats vid") == ["videos"]


def test_options_are_offered_where_nothing_else_can_come():
    assert "--help" in (ask("platforms ") or [])
    assert not [word for word in ask("twitch ") or [] if word.startswith("-")]


@pytest.mark.parametrize("source", ["--load", "variable"])
def test_platforms_of_your_own_are_completed(shapes, monkeypatch, capfd, source):
    given = f"--load {shapes} "
    if source == "variable":
        monkeypatch.setenv(cli.PLATFORMS_VARIABLE, shapes)
        given = ""
    assert ask(f"{given}sh") == ["shapes"]
    assert ask(f"{given}twit") == ["twitch"]
    assert ask(f"{given}shapes --unit ") == ["cm", "inch"]
    assert ask(f"{given}shapes draw ro") == ["round"]
    assert ask(f"{given}shapes draw round ") == ["sides"]
    assert ask(f"{given}shapes draw round --no-") == ["--no-loud"]
    capfd.readouterr()
    assert main(["complete-line", "zsh", *given.split(), "shapes", ""]) == 0
    out, err = capfd.readouterr()
    assert (out.splitlines()[0], err) == ("draw:Draw: a shape.", "")


def test_a_platform_called_completion_comes_first(shapes):
    platforms = {"completion": importlib.import_module(shapes).ShapesClient}
    assert ask("completion dr", platforms) == ["draw"]
    assert dict(cli._candidates([], "", platforms) or [])["completion"] == "Shapes: all of them"
    out = io.StringIO()
    assert main(["completion", "--help"], platforms=platforms, stdout=out) == 0
    assert "starting points:" in out.getvalue()


def test_one_platform_is_found_without_the_others():
    assert {name: one_platform(name) for name in BUILT_IN} == {
        name: {name: cls} for name, cls in all_platforms().items()
    }
    assert one_platform("GitHub") == one_platform("github")
    assert one_platform("reddit") == one_platform("..client") == {}
    script = (
        "import sys; from socialreaper.cli import main; main(['complete-line', 'fish', *%r]); "
        "print([name for name in sys.modules if name.startswith('socialreaper.platforms.')"
        " and '._' not in name])"
    )
    for words, imported in ((["tw"], []), (["twitch", ""], ["socialreaper.platforms.twitch"])):
        ran = subprocess.run(  # noqa: S603
            [sys.executable, "-c", script % (words,)], capture_output=True, text=True, check=True
        )
        assert ran.stdout.splitlines()[-1] == str(imported)


def _lines(cls: type[Client], name: str) -> list[list[str]]:
    """A line up to each step of a platform, by way of every step it can come after."""
    lines, seen, todo = [], set(), [(cls, [name])]
    while todo:
        target, before = todo.pop()
        for step, _ in cli._summaries(target):
            method = getattr(target, step.replace("-", "_"))
            needed = [p for p in cli._parameters(method)[1:] if p.has_place and p.required]
            words = [*before, step, *(p.choices[0] if p.choices else "1" for p in needed)]
            if (target, step) not in seen:
                seen.add((target, step))
                lines.append(words)
                following = cli._query_class(method)
                if following is not None:
                    todo.append((following, words))
    return lines


@pytest.mark.parametrize("name", sorted(BUILT_IN))
def test_a_run_accepts_what_is_offered(name):
    """Nothing is called: --help at the end stops a run once it has read the line."""
    cls = all_platforms()[name]
    platforms = {name: cls}
    lines = _lines(cls, name)
    assert lines
    run_wide = {option for names, _, _ in cli.OPTIONS for option in names}
    for line in [[name], *lines]:
        candidates = [*(cli._candidates(line, "", platforms) or [])]
        candidates += cli._candidates(line, "-", platforms) or []
        assert candidates, line
        for text, about in candidates:
            if text in run_wide and line not in ([name], lines[0]):
                continue
            out, err = io.StringIO(), io.StringIO()
            tried = [*line, text, *(["a=b"] if text in ("-P", "--param") else []), "--help"]
            status = main(tried, platforms=platforms, stdout=out, stderr=err)
            assert (status, err.getvalue()) == (0, ""), tried
            assert about == " ".join(about.split())


def test_what_is_wrong_is_not_said(shapes, capfd):
    Path("broken_tab.py").write_text("raise SystemExit('no')")
    asked = [
        [],
        ["bash"],
        ["bash", "socialreaper twitch user 'a"],
        ["bash", "socialreaper $(", ""],
        ["fish"],
        ["fish", "reddit", ""],
        ["fish", "--load", shapes, "shapes", "draw", "--nope", ""],
        ["zsh", "twitch", "user", "--limit", "x", "nope", ""],
    ]
    for arguments in asked:
        assert main(["complete-line", *arguments]) == 0
        assert capfd.readouterr() == ("", ""), arguments
    for module in ("broken_tab", "no_such_module"):
        assert main(["complete-line", "bash", f"socialreaper --load {module} twit", "twit"]) == 0
        assert capfd.readouterr() == ("twitch\n", "")


def in_bash(line: str, replaced: str) -> list[str]:
    out = io.StringIO()
    assert main(["complete-line", "bash", line, replaced], stdout=out) == 0
    return out.getvalue().splitlines()


@pytest.mark.parametrize(
    ("line", "replaced", "answer"),
    [
        ("socialreaper twi", "twi", ["twitch"]),
        ("socialreaper 'twi", "twi", ["twitch"]),
        ("~/bin/socialreaper -o 'a b.csv' twi", "twi", ["twitch"]),
        # Bash parts a word at = and :, and replaces only what comes after.
        ("socialreaper --format=js", "js", ["jsonl", "json"]),
        ("socialreaper --format=", "", ["jsonl", "json", "csv"]),
        ("socialreaper --format='js", "js", ["jsonl", "json"]),
        # It does not where COMP_WORDBREAKS has neither.
        ("socialreaper --format=js", "--format=js", ["--format=jsonl", "--format=json"]),
        ("socialreaper --load shapes_tab shapes draw at:", "", ["//did:plc:abc"]),
        ("socialreaper --load shapes_tab shapes draw at://did:p", "p", ["plc:abc"]),
        (
            'socialreaper --load shapes_tab shapes draw "at://did:p',
            "at://did:p",
            ["at://did:plc:abc"],
        ),
        ("socialreaper --load shapes_tab shapes draw two", "two", [r"two\ words"]),
        (r"socialreaper --load shapes_tab shapes draw two\ w", r"two\ w", [r"two\ words"]),
        ('socialreaper --load shapes_tab shapes draw "two', "two", ["two words"]),
        (
            'socialreaper --load shapes_tab shapes draw "',
            "",
            [
                "at://did:plc:abc",
                "two words",
                "it's",
                r"\$HOME",
                "round",
            ],
        ),
        (
            "socialreaper --load shapes_tab shapes draw '",
            "",
            [
                "at://did:plc:abc",
                "two words",
                r"it'\''s",
                "$HOME",
                "round",
            ],
        ),
        ("socialreaper --load shapes_tab shapes draw i", "i", [r"it\'s"]),
        ("socialreaper --load shapes_tab shapes draw at://did:plc:abc si", "si", ["sides"]),
        ('socialreaper --load shapes_tab shapes draw "it\'s" si', "si", ["sides"]),
        ("socialreaper -o ", "", ["\tfiles"]),
        ("socialreaper twitch top-games > ", "", ["\tfiles"]),
        ("socialreaper twitch top-games 2>>'a b", "a b", ["\tfiles"]),
        ("socialreaper twitch >out.jsonl 2> 'a b' top-g", "top-g", ["top-games"]),
        ("socialreaper twitch 2>&1 top-g", "top-g", ["top-games"]),
        ("socialreaper youtube search 'a > b' vid", "vid", ["videos"]),
        (r"socialreaper youtube search \> vid", "vid", ["videos"]),
    ],
)
def test_the_line_as_bash_gives_it(shapes, line, replaced, answer):
    assert in_bash(line, replaced) == answer


def test_the_command_that_prints_the_scripts():
    for shell in ("bash", "zsh", "fish"):
        out = io.StringIO()
        assert main(["completion", shell], stdout=out) == 0
        assert out.getvalue() == cli._COMPLETION_SCRIPTS[shell]
    shown = []
    for words in ("completion", "completion --help", "help completion", "completion bash -h"):
        out = io.StringIO()
        assert main(words.split(), stdout=out) == 0
        shown.append(out.getvalue())
    assert len({*shown}) == 1
    assert 'eval "$(socialreaper completion bash)"' in shown[0]


@pytest.mark.parametrize(
    ("words", "message"),
    [
        ("tcsh", "SHELL is one of bash, zsh, fish, not 'tcsh'"),
        ("bash zsh", "completion has no place for 'zsh'; it takes SHELL"),
        ("bash -o x", "completion has no --output; write > FILE after it"),
    ],
)
def test_a_wrong_completion_command(words, message):
    out, err = io.StringIO(), io.StringIO()
    assert main(["completion", *words.split()], stdout=out, stderr=err) == 2
    assert (out.getvalue(), err.getvalue()) == ("", f"socialreaper: {message}\n")


# -- the real shells -----------------------------------------------------------------

#: Stands in for the command. It answers the scripts, and writes down what a line
#: that is run gives it.
COMMAND = """#!{python}
import json, sys
from pathlib import Path

if sys.argv[1:2] in (["complete-line"], ["completion"]):
    from socialreaper.cli import main

    sys.exit(main())
Path("ran.part").write_text(json.dumps(sys.argv[1:]))
Path("ran.part").rename("ran.json")
"""


class Terminal:
    """A shell on a pseudo-terminal, with completion installed as the help says."""

    def __init__(self, shell: str, home: Path) -> None:
        self.home = home
        command = home / "bin" / "socialreaper"
        command.parent.mkdir()
        command.write_text(COMMAND.format(python=sys.executable))
        command.chmod(0o755)
        env = {
            "HOME": str(home),
            "PATH": f"{command.parent}:{os.environ['PATH']}",
            "PYTHONPATH": str(ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "LANG": "C.UTF-8",
            "TERM": "dumb" if shell == "bash" else "xterm",
        }
        install = f'eval "$(socialreaper completion {shell})"\n'
        if shell == "bash":
            (home / "rc").write_text(f"{install}bind 'set show-all-if-ambiguous on'\n")
            argv = ["bash", "--noprofile", "--rcfile", str(home / "rc"), "-i"]
        elif shell == "zsh":
            (home / ".zshrc").write_text(f"autoload -U compinit\ncompinit -D -u\n{install}")
            argv = ["zsh", "-d", "-i"]
        else:
            folder = home / ".config" / "fish" / "completions"
            folder.mkdir(parents=True)
            (folder / "socialreaper.fish").write_text(cli._COMPLETION_SCRIPTS["fish"])
            argv = ["fish", "-i"]
        self.fd, terminal = os.openpty()
        start = "import os, sys; os.login_tty(0); os.execvp(sys.argv[1], sys.argv[1:])"
        self.process = subprocess.Popen(  # noqa: S603
            [sys.executable, "-c", start, *argv], stdin=terminal, cwd=home, env=env
        )
        os.close(terminal)

    def read(self, until: Any, seconds: float = 30) -> str:
        """What the terminal shows until ``until()`` is true."""
        shown = b""
        end = time.monotonic() + seconds
        while not until() and time.monotonic() < end:
            if select.select([self.fd], [], [], 0.05)[0]:
                with contextlib.suppress(OSError):
                    part = os.read(self.fd, 65536)
                    shown += part
                    if b"\x1b[c" in part or b"\x1b[0c" in part:
                        # fish waits for a terminal to say what it is.
                        os.write(self.fd, b"\x1b[?62c")
        return shown.decode(errors="replace")

    def run(self, line: str) -> tuple[list[str], str]:
        """Type a line, press Enter, and return the arguments of the command and what was shown."""
        ran = self.home / "ran.json"
        ran.unlink(missing_ok=True)
        os.write(self.fd, f"{line}\r".encode())
        shown = self.read(ran.exists)
        assert ran.exists(), shown
        return json.loads(ran.read_text()), shown

    def close(self) -> None:
        self.process.kill()
        self.process.wait()
        os.close(self.fd)


@pytest.fixture(params=["bash", "zsh", "fish"])
def terminal(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if not hasattr(os, "login_tty"):
        pytest.skip("needs a terminal")
    if not shutil.which(request.param):
        pytest.skip(f"{request.param} is not installed")
    (tmp_path / "shapes_tab.py").write_text(SHAPES)
    (tmp_path / "some file.csv").touch()
    shell = Terminal(request.param, tmp_path)
    try:
        yield shell
    finally:
        shell.close()


def test_a_shell_completes_a_line(terminal):
    own = "--load shapes_tab shapes"
    at = "at://did:plc:abc"
    lines = {
        "twi\ttop-g\t": ["twitch", "top-games"],
        "twitch user a videos --sort v\t": ["twitch", "user", "a", "videos", "--sort", "views"],
        "twitch user a videos --sort=v\t": ["twitch", "user", "a", "videos", "--sort=views"],
        f"bluesky post {at}/x/1 repo\t": ["bluesky", "post", f"{at}/x/1", "reposts"],
        f"{own} draw at://did:\t": [*own.split(), "draw", at],
        f"{own} draw 'at://did:\t": [*own.split(), "draw", at],
        f"{own} draw tw\t": [*own.split(), "draw", "two words"],
        f'{own} draw "tw\t': [*own.split(), "draw", "two words"],
        f"{own} draw it\t": [*own.split(), "draw", "it's"],
        f"{own} draw 'it\t": [*own.split(), "draw", "it's"],
        f"{own} draw \\$H\t": [*own.split(), "draw", "$HOME"],
        f"{own} draw round --fill=a\t": [*own.split(), "draw", "round", "--fill=a:b"],
        f"{own} draw two\\ words --fill da\t": [
            *own.split(), "draw", "two words", "--fill", "dark red",
        ],
        "twitch -o som\t": ["twitch", "-o", "some file.csv"],
        "twitch --output=som\t": ["twitch", "--output=some file.csv"],
        "twitch > som\t": ["twitch"],
        'youtube search "it\'s a vid\t"': ["youtube", "search", "it's a vid"],
        "--load no_such_module twitch us\tx": ["--load", "no_such_module", "twitch", "userx"],
        "reddit \tx": ["reddit", "x"],
    }  # fmt: skip
    for line, arguments in lines.items():
        ran, shown = terminal.run(f"socialreaper {line}")
        assert ran == arguments, (line, shown)
        for word in ("Traceback", "rror", "socialreaper:", "loading", "not found"):
            assert word not in shown, (line, shown)
    assert not (terminal.home / "som").exists()
