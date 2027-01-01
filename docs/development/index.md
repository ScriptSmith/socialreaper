# Development

## Setting up

socialreaper uses [uv](https://docs.astral.sh/uv/). From a clone:

```sh
uv sync            # creates .venv with the package, test and docs tools
uv run pytest      # runs the tests
```

## Checks

CI runs all of these on every pull request. Run them before pushing:

```sh
uv run pytest
uv run ruff check
uv run ruff format --check
uv run ty check
uv run sphinx-build --fail-on-warning docs docs/_build/html
```

`uv run ruff format` and `uv run ruff check --fix` fix most of what they
report.

The docs tools need Python 3.13 or later, and `uv sync` leaves them out on an older
one. `uv sync --python 3.14` makes `.venv` again with a Python that has them.

## Tests

The tests never touch the network. Each platform has two kinds of test:
hand-written ones that answer requests from `MockTransport` and always run,
and recorded ones that replay real API responses from cassettes in
`tests/cassettes/<platform>/`. Both run twice, once through the synchronous
API and once through the asynchronous one.

Recordings are never committed or published, anonymised or not, because real
responses name real people. They stay on the machine that made them
(`tests/cassettes/` is in `.gitignore`). To make them, put credentials in
`.env` (see `.env.example`) and run:

```sh
uv run pytest tests/test_twitch.py --record   # call the real API and write the recordings
uv run pytest tests/test_twitch.py --live     # call the real API, write nothing
```

`tests/handwritten/<platform>/` holds cassettes that were written by hand with
invented data, and these are in git. A test without a recording replays the one
there with its name. If there is none either, the test is skipped. CI has no
recordings, so it skips those tests too, and pytest counts them in one line of
its summary. [](platforms.md) says what a file in `tests/handwritten` can hold.

Tests for a platform whose credentials are missing are skipped. Recording
removes credentials. The rules in each platform's `ANONYMISE`, which the
`Anonymiser` in `tests/anonymiser.py` applies, replace members of the public with
stand-ins before a cassette is saved. Record one platform at a time, and use `-k`
to record a single test: some APIs charge per request or have small daily quotas.

## Layout

| Path | What it holds |
| --- | --- |
| `socialreaper/client.py` | The `Client` base class and the request pipeline: credentials, pacing, retries, errors. |
| `socialreaper/query.py` | Queries and the nodes they are built from; the synchronous and asynchronous drivers. |
| `socialreaper/http.py`, `transport.py` | Requests and responses as data, and the only code that talks to httpx2. |
| `socialreaper/auth.py`, `ratelimit.py`, `credentials.py` | Credentials, pacing and environment variables. |
| `socialreaper/redact.py` | Keeps the credentials that a client holds out of text, checkpoints and other hosts. |
| `socialreaper/openapi.py`, `graphql.py` | Calls driven by OpenAPI descriptions, and GraphQL queries. |
| `socialreaper/platforms/` | One module per platform. |
| `socialreaper/cli.py` | The command line, generated from the platform classes. |
| `socialreaper/tools.py` | Output helpers. |
| `socialreaper/testing.py` | Mock, recording and replaying transports, used by the tests and available to users. |

Platform code never performs I/O. It builds requests and reads responses as
data, and one driver runs it synchronously while another runs it with
asyncio. That is how one implementation serves both APIs without the two
drifting apart. [](platforms.md) explains how to add a platform.

## What we do not handle

The library refuses these or leaves them as they are. Handling them has cost more code
and more faults than they were worth, so please don't add it.

- An output file that something else changed between two runs with a checkpoint. The
  next run refuses it before the first request.
- Adding to a file that is not in UTF-8.
- A credential that a caller puts into `params=` or `headers=`. It is a value like any
  other, and shows in errors, logs and checkpoints.
- A user name or a password in a URL. It is refused, except for a proxy.
- What other libraries log at `DEBUG`, such as the headers that httpcore2 writes there.
- The address of a web page with a port in it.
- Half of an emoji in the summaries that the `operations` command prints, where the API
  description cut the text off.

Before you file an issue for another edge case, ask these questions in order:

1. Can the input be refused, in one place?
2. Can the feature that lets it in be dropped?
3. Has a user hit it, or does it lose data or leak a credential in normal use of a
   built-in platform?

If the answer to one of the first two is yes, do that. Otherwise file the issue only if
the answer to the third is yes. Without that rule most issues came up while another was
being fixed, and the list never got shorter.

## Releasing

1. Run `uv run pytest` on a machine that has the recordings, and check that it
   skips no recorded test. CI and the release workflow cannot do this. Someone
   without the recordings has to ask the maintainer.
2. Update the version in `pyproject.toml` (`uv version 2.0.1`) and add a
   section to `CHANGELOG.md`. For 2.0.0 itself, also take the
   `>=2.0.0rc1` out of the install commands in the README, the quickstart and
   the command line guide, delete what the first two say about a release
   candidate, and change the classifier from Beta.
3. Commit, then publish a GitHub release whose tag is the version, such as
   `v2.0.1`.
4. The release workflow runs the tests and builds the package in one job.
   A second job, the only one allowed to publish, takes the built files and
   uploads them to PyPI using trusted publishing. It runs none of the
   project's code.

```{toctree}
:hidden:

platforms
```
