#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyte>=0.8"]
# ///
"""Records docs/demo.svg: socialreaper's command line and then its Python library, run on
made-up data in a sandbox with a home of its own and no network. The answers come from
fake_api.py, which stands in for YouTube, X, Bluesky, Pinterest, Kick, Mastodon and Hacker
News.

    uv run docs/demo/record.py

It needs bwrap, which gives the sandbox its own /home and /tmp and no network; Python 3.14
or later at /usr/bin/python3 (or named with --python, outside /home), whose REPL the demo
types into; jq in /usr/bin, which the demo runs; uv, which installs socialreaper from this
checkout into a virtual environment for the sandbox; and npx, which runs svg-term-cli to turn
the recording into an SVG.
"""

import argparse
import codecs
import fcntl
import json
import os
import pty
import random
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from pathlib import Path

import pyte

COLS, ROWS = 100, 24
HOME = "/home/demo"
REPO = Path(__file__).resolve().parents[2]
# The width of a column in svg-term's font.
CELL = 1.67 * 0.6
PROMPT = "~ $"
# What the sandbox's environment gives the clients that need credentials. fake_api.py
# accepts anything.
CREDENTIALS = {
    "SOCIALREAPER_YOUTUBE_API_KEY": "demo",
    "SOCIALREAPER_X_BEARER_TOKEN": "demo",
    "SOCIALREAPER_PINTEREST_ACCESS_TOKEN": "demo",
    "SOCIALREAPER_KICK_CLIENT_ID": "demo",
    "SOCIALREAPER_KICK_CLIENT_SECRET": "demo",
    "SOCIALREAPER_MASTODON_INSTANCE_URL": "https://mastodon.example",
}

rng = random.Random(2026)


class Recorder:
    """A terminal in a pty, emulated by pyte so that questions about where the cursor is
    get answers, with everything it prints kept as an asciicast."""

    def __init__(self, argv, env):
        self.screen = pyte.Screen(COLS, ROWS)
        self.stream = pyte.ByteStream(self.screen)
        self.events = []
        self.lock = threading.Lock()
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        pid, self.fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
            os.execvpe(argv[0], argv, env)
        self.pid = pid
        self.screen.write_process_input = lambda reply: os.write(self.fd, reply.encode())
        self.start = time.monotonic()
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()

    def read(self):
        while True:
            ready, _, _ = select.select([self.fd], [], [], 0.1)
            if not ready:
                continue
            try:
                data = os.read(self.fd, 65536)
            except OSError:
                return
            if not data:
                return
            with self.lock:
                now = round(time.monotonic() - self.start, 3)
                text = self.decoder.decode(data)
                # The REPL's redraw of a line can come in two pieces, the first without the
                # cursor. They go into one frame, so that the cursor doesn't flicker.
                if self.events and now - self.events[-1][0] < 0.01:
                    self.events[-1][2] += text
                else:
                    self.events.append([now, "o", text])
                self.stream.feed(data)

    def text(self):
        with self.lock:
            return "\n".join(self.screen.display)

    def wait_for(self, text, times=1, timeout=20):
        """Waits until `text` is on the screen, or `times` times over."""
        end = time.monotonic() + timeout
        while self.text().count(text) < times:
            if time.monotonic() > end:
                sys.exit(f"timed out waiting for {text!r}; the screen shows:\n{self.text()}")
            time.sleep(0.05)

    def wait_prompt(self, prompt, timeout=20):
        """Waits until the line the cursor is on holds nothing but the prompt."""
        end = time.monotonic() + timeout
        while True:
            with self.lock:
                line = self.screen.display[self.screen.cursor.y].strip()
            if line == prompt:
                return
            if time.monotonic() > end:
                sys.exit(f"timed out waiting for {prompt!r}; the screen shows:\n{self.text()}")
            time.sleep(0.05)

    def send(self, keys):
        os.write(self.fd, keys.encode())

    def type(self, text, pause=0.35):
        for ch in text:
            self.send(ch)
            time.sleep(rng.uniform(0.03, 0.07))
        time.sleep(pause)

    def save(self, path):
        header = {"version": 2, "width": COLS, "height": ROWS, "env": {"TERM": "xterm-256color"}}
        with open(path, "w") as f:
            f.write(json.dumps(header) + "\n")
            f.writelines(json.dumps(event) + "\n" for event in self.events)
            # An event at the end, so that the last frame stays up until the recording loops.
            f.write(json.dumps([self.end, "o", ""]) + "\n")

    def close(self):
        self.end = round(time.monotonic() - self.start, 3)
        os.kill(self.pid, 9)
        os.waitpid(self.pid, 0)


def run(r, command, until, pause):
    """Types a command at the shell, and waits for `until` and the prompt after it."""
    r.type(command, pause=0.3)
    r.send("\r")
    r.wait_for(until)
    r.wait_prompt(PROMPT)
    time.sleep(pause)


def demo(r):
    """What the recording shows: the command line, then the Python library."""
    r.wait_prompt(PROMPT)
    time.sleep(0.6)
    run(
        r,
        "socialreaper youtube channel @ExampleWorkshop videos comments --common -o comments.csv",
        "to comments.csv",
        1.2,
    )
    run(r, "head -2 comments.csv", "@SanDiegoZoo", 3)
    r.type(
        "socialreaper x user ExampleWorkshop posts --limit 1200 -o posts.jsonl "
        "--checkpoint posts.state"
    )
    r.send("\r")
    r.wait_for("waiting")
    r.wait_for(" 700 items")
    time.sleep(0.15)
    r.send("\x03")
    r.wait_for("checkpoint saved to")
    r.wait_prompt(PROMPT)
    time.sleep(1.8)
    r.send("\x1b[A")
    time.sleep(0.8)
    r.send("\r")
    r.wait_for("continuing from")
    r.wait_for("items to posts.jsonl", times=2)
    r.wait_prompt(PROMPT)
    time.sleep(1.5)
    run(
        r,
        "tail -1 posts.jsonl | jq '{created_at, text, likes: .public_metrics.like_count}'",
        '"likes":',
        3,
    )
    # svg-term scrolls one line too few at the bottom of the screen, so the Python part
    # starts at the top and fits on it.
    r.send("\x0c")
    time.sleep(0.5)

    def line(code, pause=1.0):
        r.type(code, pause=0.3)
        r.send("\r")
        r.wait_prompt(">>>")
        time.sleep(pause)

    def block(*lines, pause):
        # The REPL indents a line as much as the one before, or more after a colon, by
        # itself. An empty line ends a block, and Backspace takes an indent away.
        for code in lines:
            r.type(code, pause=0.2)
            r.send("\r")
            time.sleep(0.3)
        r.wait_prompt(">>>")
        time.sleep(pause)

    r.type("python -q -m asyncio", pause=0.3)
    r.send("\r")
    r.wait_prompt(">>>")
    time.sleep(1)
    line("from socialreaper import Bluesky, Pinterest, Kick, Mastodon, HackerNews", pause=0.5)
    block(
        'for post in Bluesky().profile("workshop.example").posts(limit=3).common():',
        'print(post["text"])',
        "",
        pause=2,
    )
    block(
        "pins, streams, toots, stories = await asyncio.gather(",
        "    Pinterest.from_env().pins().common().acollect(),",
        "Kick.from_env().livestreams(limit=50).acollect(),",
        'Mastodon.from_env().hashtag("python", limit=100).common().acollect(),',
        "HackerNews().top(limit=30).common().acollect(),",
        "\x7f)",
        pause=0.6,
    )
    line("len(pins), len(streams), len(toots), len(stories)", pause=1.2)
    block(
        "for post in pins[0], toots[0], stories[0]:",
        'print(post["platform"], post["author"], post["created_at"])',
        "",
        pause=4.5,
    )


def venv(root, python):
    """A virtual environment with socialreaper installed from this checkout, whose requests
    fake_api.py answers. It is made out here and used at ~/.venv in the sandbox, so it is
    relocatable, and its Python is one from outside /home, which the sandbox hides."""
    path = root / "venv"
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    make = ["uv", "--quiet", "venv", "--relocatable", "--python", str(python), str(path)]
    subprocess.run(make, check=True, env=env)
    install = ["uv", "--quiet", "pip", "install", "--python", str(path / "bin/python")]
    # uv would otherwise build it again only when pyproject.toml changes.
    install += ["--refresh-package", "socialreaper", "--compile-bytecode", f"{REPO}[cli]"]
    subprocess.run(install, check=True, env=env)
    (site,) = (path / "lib").glob("python3*/site-packages")
    shutil.copy(REPO / "docs/demo/fake_api.py", site / "fake_api.py")
    (site / "sitecustomize.py").write_text("import fake_api\n\nfake_api.install()\n")
    subprocess.run([str(path / "bin/python"), "-m", "compileall", "-q", str(site)], check=True)
    return path


def sandbox(root, environment):
    """The command that starts bash in the sandbox, with its home and /tmp made under `root`."""
    home, tmp = root / "home", root / "tmp"
    (home / ".venv").mkdir(parents=True)
    tmp.mkdir()
    (home / ".bashrc").write_text(
        "PS1='\\[\\e[1;34m\\]\\w\\[\\e[0m\\] \\$ '\nHISTFILE=/dev/null\nunset PROMPT_COMMAND\n"
    )
    (root / "passwd").write_text(f"demo:x:{os.getuid()}:{os.getgid()}:demo:{HOME}:/bin/bash\n")
    (root / "group").write_text(f"demo:x:{os.getgid()}:\n")
    argv = ["bwrap", "--ro-bind", "/", "/", "--dev-bind", "/dev", "/dev", "--proc", "/proc"]
    argv += ["--tmpfs", "/home", "--bind", str(home), HOME, "--bind", str(tmp), "/tmp"]
    argv += ["--ro-bind", str(environment), f"{HOME}/.venv"]
    argv += ["--ro-bind", str(root / "passwd"), "/etc/passwd"]
    argv += ["--ro-bind", str(root / "group"), "/etc/group"]
    argv += ["--chdir", HOME, "--die-with-parent", "--unshare-net"]
    argv += ["--unshare-uts", "--hostname", "demo"]
    argv += ["--clearenv", "--setenv", "HOME", HOME, "--setenv", "USER", "demo"]
    argv += ["--setenv", "SHELL", "/bin/bash"]
    argv += ["--setenv", "PATH", f"{HOME}/.venv/bin:/usr/local/bin:/usr/bin:/bin"]
    argv += ["--setenv", "TERM", "xterm-256color", "--setenv", "LANG", "C.UTF-8"]
    for name, value in CREDENTIALS.items():
        argv += ["--setenv", name, value]
    argv += ["/bin/bash", "--noprofile", "--rcfile", f"{HOME}/.bashrc", "-i"]
    return argv


def draw_progress(svg):
    """Adds a bar below the terminal that fills as the recording plays, so that readers can see
    when it will start again. It takes as long as svg-term's animation, and starts with it."""
    text = svg.read_text()
    duration = re.search(r'\bdur="([\d.]+s)"', text).group(1)
    # The terminal is the <svg> with a viewBox; the bar goes 3 below it, as wide as its columns.
    term = re.search(r"<svg[^>]*viewBox[^>]*>", text).group(0)

    def attr(name):
        return float(re.search(rf'\b{name}="([\d.]+)"', term).group(1))

    scale = attr("width") / float(re.search(r'viewBox="0 0 ([\d.]+)', term).group(1))
    x, y, w, h = attr("x"), attr("y") + attr("height") + 3, COLS * CELL * scale, 3
    rect = f'<rect x="{x:g}" y="{y:.2f}" width="{w:.2f}" height="{h}" rx="1.5"'
    bar = (
        f'{rect} fill="rgb(55,61,71)"/>{rect} fill="rgb(111,119,131)">'
        f'<animate attributeName="width" from="0" to="{w:.2f}" dur="{duration}" repeatCount="indefinite"/>'
        "</rect>"
    )
    end = text.rindex("</svg>")
    svg.write_text(text[:end] + bar + text[end:])


def compact(svg):
    """Rounds svg-term's coordinates to thousandths of a column or line and writes its
    references the short way, which makes the file about a third smaller and the picture
    no different."""
    text = re.sub(
        r'(?<=")-?\d+\.\d{4,}(?=")', lambda m: f"{float(m.group(0)):.3f}", svg.read_text()
    )
    svg.write_text(text.replace('<use xlink:href="', '<use href="').replace("></use>", "/>"))


def share(svg):
    """Draws the lines that a frame starts with once, when the frame before or after it
    starts with the same lines, and uses them from both. Typing on a full screen then
    doesn't copy the whole screen for every key, which makes the file about two fifths
    smaller and the picture no different."""
    text = svg.read_text()
    frames = list(re.finditer(r'(<svg x="\d+">)(.*?)</svg>', text, re.S))
    # Each frame is the window's background, then the cursor if it shows, then the lines.
    parts = [re.findall(r"<use[^>]*/>|<text[^>]*>.*?</text>", m.group(2), re.S) for m in frames]
    split = []
    for found in parts:
        lead = 1 + (len(found) > 1 and found[1].startswith('<use href="#b"'))
        split.append((found[:lead], found[lead:]))

    def common(a, b):
        n = 0
        while n < min(len(a), len(b)) and a[n] == b[n]:
            n += 1
        return n

    groups = {}
    bodies = []
    for i, (lead, lines) in enumerate(split):
        near = [split[j][1] for j in (i - 1, i + 1) if 0 <= j < len(split)]
        n = max(common(lines, other) for other in near)
        if n >= 2:
            name = groups.setdefault("".join(lines[:n]), f"s{len(groups)}")
            lines = [f'<use href="#{name}"/>', *lines[n:]]
        bodies.append("".join(lead + lines))
    pieces, start = [], 0
    for m, body in zip(frames, bodies, strict=True):
        pieces += [text[start : m.start()], m.group(1), body, "</svg>"]
        start = m.end()
    text = "".join([*pieces, text[start:]])
    defined = "".join(f'<g id="{name}">{lines}</g>' for lines, name in groups.items())
    svg.write_text(text.replace("</defs>", defined + "</defs>", 1))


def stack(svg):
    """Draws every frame in the same place, and animates which of them is shown. svg-term puts
    them side by side and slides them past, so in a picture that is scaled each one starts at
    another fraction of a pixel, and lines that don't change jump up and down. What doesn't
    play animations shows the last frame.

    svg-term's columns are a little wider than it takes them to be, so a full line is let out
    over the edge of the terminal, into the window's margin."""
    text = svg.read_text()
    strip = re.search(r'<g class="(\w+)"><svg x="0" y="0" width="\d+">(.*)</svg></g>', text, re.S)
    frames = re.findall(r'<svg x="\d+">(.*?)</svg>', strip.group(2), re.S)
    rule = re.search(rf"\.{strip.group(1)}\{{animation-duration:([\d.]+s);[^}}]*\}}", text)
    keyframes = re.search(r"@keyframes \w+\{((?:[^{}]*\{[^{}]*\})*)\}", text)
    times = [float(percent) / 100 for percent in re.findall(r"([\d.]+)%\{", keyframes.group(1))]
    if len(times) != len(frames):
        sys.exit(f"svg-term made {len(frames)} frames but {len(times)} times for them")
    shown = (
        f'<use href="#f{len(frames) - 1}"><animate attributeName="href" calcMode="discrete" '
        f'values="{";".join(f"#f{n}" for n in range(len(frames)))}" '
        f'keyTimes="{";".join(f"{t:.4f}" for t in times)}" '
        f'dur="{rule.group(1)}" repeatCount="indefinite"/></use>'
    )
    defined = "".join(f'<g id="f{n}">{frame}</g>' for n, frame in enumerate(frames))
    text = text.replace(strip.group(0), shown).replace("</defs>", defined + "</defs>", 1)
    text = text.replace(keyframes.group(0), "")
    svg.write_text(text.replace(rule.group(0), "svg,symbol{overflow:visible}"))


def draw(cast, out):
    """Turns the asciicast into the SVG."""
    # svg-term's optimizer gives different styles the same class name, so it is left out.
    svg_term = ["npx", "-y", "svg-term-cli@2.1.1", "--in", str(cast), "--out", str(out), "--window"]
    svg_term += ["--width", str(COLS), "--height", str(ROWS), "--no-optimize"]
    subprocess.run(svg_term, check=True, env={**os.environ, "npm_config_loglevel": "error"})
    compact(out)
    share(out)
    stack(out)
    draw_progress(out)


def record(work, environment, out, cast):
    root = work / "sandbox"
    r = Recorder(sandbox(root, environment), {"PATH": os.environ["PATH"]})
    try:
        demo(r)
    finally:
        r.close()
    # svg-term draws faint text as bright as the rest, so it gets the grey a terminal would use.
    for event in r.events:
        event[2] = event[2].replace("\x1b[2m", "\x1b[38;2;111;119;131m")
    cast = cast or root / "demo.cast"
    r.save(cast)
    draw(cast, out)
    sys.stdout.write(f"wrote {out}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    python = Path("/usr/bin/python3")
    parser.add_argument("--python", type=Path, default=python, help="the Python to run")
    parser.add_argument("--cast", type=Path, help="also keep the asciicast in this file")
    args = parser.parse_args()
    for tool in ["bwrap", "jq", "npx", "uv"]:
        if not shutil.which(tool):
            sys.exit(f"{tool} isn't installed")
    version = subprocess.run(
        [str(args.python), "-c", "import sys; print(sys.version_info >= (3, 14))"],
        capture_output=True,
        text=True,
        check=False,
    )
    if version.stdout.strip() != "True":
        sys.exit(f"{args.python} isn't Python 3.14 or later")
    if args.python.resolve().is_relative_to("/home"):
        sys.exit(f"{args.python} is under /home, which the sandbox hides")

    with tempfile.TemporaryDirectory(prefix="socialreaper-demo-") as work:
        work = Path(work)
        environment = venv(work, args.python)
        record(work, environment, REPO / "docs/demo.svg", args.cast)


if __name__ == "__main__":
    main()
