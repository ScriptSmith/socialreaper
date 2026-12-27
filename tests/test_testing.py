"""The recording, replaying and scrubbing that the platform tests rely on."""

from __future__ import annotations

import asyncio
import errno
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from socialreaper import Client, Request
from socialreaper.auth import ClientCredentialsAuth
from socialreaper.testing import (
    REDACTED,
    Cassette,
    CassetteMismatch,
    MockTransport,
    RecordingTransport,
    ReplayTransport,
    Scrubber,
    instant,
    json_response,
)
from socialreaper.transport import TransportError

from .anonymiser import (
    Anonymiser,
    Recording,
    Rule,
    _each_string,
    _fake_handle,
    _fake_url,
    _scrub_emails,
)

SECRET = "sk-live-0123456789"


def test_scrubber_redacts_sensitive_names_in_requests():
    scrubbed = Scrubber().request(
        Request(
            "POST",
            "https://api.test/token",
            {"key": SECRET, "q": "cats", "access_token": SECRET},
            {"Authorization": f"Bearer {SECRET}"},
            json={"password": SECRET, "nested": {"refresh_token": SECRET, "keep": 1}},
            data={"client_secret": SECRET, "grant_type": "client_credentials"},
        )
    )
    assert SECRET not in json.dumps(scrubbed)
    assert "headers" not in scrubbed
    assert scrubbed["params"] == {"key": REDACTED, "q": "cats", "access_token": REDACTED}
    assert scrubbed["json"]["nested"] == {"refresh_token": REDACTED, "keep": 1}
    assert scrubbed["data"]["grant_type"] == "client_credentials"


def test_scrubber_redacts_known_secret_values_anywhere():
    scrubber = Scrubber([SECRET])
    response = json_response({"echo": f"you sent {SECRET}", "list": [SECRET, "fine"]})
    scrubbed = scrubber.response(response)
    assert scrubbed["json"] == {"echo": f"you sent {REDACTED}", "list": [REDACTED, "fine"]}
    assert scrubber.request(Request.get(f"https://api.test/users/{SECRET}"))["url"] == (
        f"https://api.test/users/{REDACTED}"
    )


def test_scrubber_redacts_tokens_inside_next_page_urls():
    body = {
        "paging": {"next": "https://graph.test/v1/me/posts?access_token=EAAB123abc&after=xyz"},
        "data": [{"link": "https://cdn.test/a.jpg?sig=deadbeef&size=large"}],
    }
    scrubbed = Scrubber().response(json_response(body))["json"]
    assert scrubbed["paging"]["next"] == (
        f"https://graph.test/v1/me/posts?access_token={REDACTED}&after=xyz"
    )
    assert scrubbed["data"][0]["link"] == f"https://cdn.test/a.jpg?sig={REDACTED}&size=large"


def test_scrubber_hides_every_credential_parameter_inside_links():
    from socialreaper.redact import CREDENTIAL_NAMES

    for name in sorted(CREDENTIAL_NAMES):
        link = f"https://graph.test/v1/me/posts?{name}=0123abcd4567ef&after=XYZ"
        assert Scrubber().text(link) == link.replace("0123abcd4567ef", REDACTED), name


def test_scrubber_redacts_token_responses():
    response = json_response({"access_token": "new-secret-token", "expires_in": 3600})
    assert Scrubber().response(response)["json"] == {"access_token": REDACTED, "expires_in": 3600}


def test_scrubber_keeps_only_useful_response_headers():
    response = json_response(
        {},
        headers={
            "Set-Cookie": "session=abc",
            "X-RateLimit-Remaining": "5",
            "x-rate-limit-reset": "123",
            "Retry-After": "3",
            "Link": '<https://api.test/next>; rel="next"',
            "X-App-Usage": "{}",
            "Server": "nginx",
            "Date": "now",
        },
    )
    assert sorted(Scrubber().response(response)["headers"]) == [
        "content-type",
        "link",
        "retry-after",
        "x-app-usage",
        "x-rate-limit-reset",
        "x-ratelimit-remaining",
    ]


def test_scrubber_ignores_short_secrets_and_takes_extra_names():
    scrubber = Scrubber(["ab", ""], names=["Session"])
    assert scrubber.text("abc") == "abc"
    assert scrubber.value({"session": "x", "other": "y"}) == {"session": REDACTED, "other": "y"}


def test_non_json_bodies_are_kept_as_text():
    scrubbed = Scrubber([SECRET]).response(json_response(text=f"oops {SECRET}", status=502))
    assert scrubbed == {
        "status": 502,
        "headers": {"content-type": "text/plain"},
        "text": f"oops {REDACTED}",
    }


def record(tmp_path, exchanges, scrubber=None):
    """Record ``(request, response)`` pairs to a cassette and return its path."""
    path = tmp_path / "platform" / "test.json"
    cassette = Cassette(path)
    queue = [response for _, response in exchanges]
    transport = RecordingTransport(MockTransport(queue), cassette, scrubber)
    for request, _ in exchanges:
        transport.send(request)
    cassette.save()
    return path


def test_record_then_replay(tmp_path):
    real = Request.get("https://api.test/items", key=SECRET, page=1)
    path = record(tmp_path, [(real, json_response({"items": [1, 2]}, headers={"Link": "x"}))])
    assert SECRET not in path.read_text()

    replay = ReplayTransport(Cassette.load(path))
    # Replay uses different credentials; they scrub to the same thing.
    answer = replay.send(Request.get("https://api.test/items", key="placeholder", page=1))
    assert answer.json() == {"items": [1, 2]}
    assert answer.headers["link"] == "x"
    assert answer.request.params["key"] == "placeholder"

    again = asyncio.run(replay.asend(Request.get("https://api.test/items", key="other", page=1)))
    assert again.json() == {"items": [1, 2]}


def test_replay_matches_on_params_and_body(tmp_path):
    path = record(
        tmp_path,
        [
            (Request.get("https://api.test/items", page=1), json_response({"page": 1})),
            (Request.get("https://api.test/items", page=2), json_response({"page": 2})),
            (Request("POST", "https://api.test/q", json={"query": "a"}), json_response({"q": "a"})),
            (Request("POST", "https://api.test/q", json={"query": "b"}), json_response({"q": "b"})),
        ],
    )
    replay = ReplayTransport(Cassette.load(path))
    assert replay.send(Request.get("https://api.test/items", page=2)).json() == {"page": 2}
    assert replay.send(Request.get("https://api.test/items", page=1)).json() == {"page": 1}
    assert replay.send(Request("POST", "https://api.test/q", json={"query": "b"})).json() == {
        "q": "b"
    }


def test_repeated_requests_replay_in_order_then_repeat_the_last(tmp_path):
    request = Request.get("https://api.test/flaky")
    path = record(
        tmp_path,
        [(request, json_response({"error": "busy"}, 503)), (request, json_response({"ok": True}))],
    )
    replay = ReplayTransport(Cassette.load(path))
    assert replay.send(request).status == 503
    assert replay.send(request).status == 200
    assert replay.send(request).status == 200


def test_an_unrecorded_request_fails_with_a_helpful_message(tmp_path):
    path = record(tmp_path, [(Request.get("https://api.test/items", page=1), json_response({}))])
    replay = ReplayTransport(Cassette.load(path))
    with pytest.raises(CassetteMismatch) as caught:
        replay.send(Request.get("https://api.test/items", page=9))
    message = str(caught.value)
    assert '"page": "9"' in message
    assert '"page": "1"' in message
    assert "--record" in message


def test_secret_values_scrub_the_same_when_recording_and_replaying(tmp_path):
    handle = "maintainer.example.social"
    path = record(
        tmp_path,
        [
            (
                Request.get("https://api.test/profile", actor=handle),
                json_response({"handle": handle}),
            )
        ],
        Scrubber([handle]),
    )
    assert handle not in path.read_text()
    replay = ReplayTransport(Cassette.load(path), Scrubber(["test-handle"]))
    answer = replay.send(Request.get("https://api.test/profile", actor="test-handle"))
    assert answer.json() == {"handle": REDACTED}


def test_mock_transport_serves_a_queue_and_raises_failures():
    transport = MockTransport([json_response({"n": 1}), TransportError("down")])
    request = Request.get("https://api.test/a")
    assert transport.send(request).json() == {"n": 1}
    with pytest.raises(TransportError):
        transport.send(request)
    with pytest.raises(AssertionError, match="no response left"):
        transport.send(request)
    assert transport.requests == [request, request, request]


def test_instant_waits_let_other_tasks_run():
    # Two requests want a token at once. The second waits for the first to
    # fetch it, which only happens if its waits give the event loop a turn.
    class Awaiting:
        async def asend(self, request):
            await asyncio.sleep(0)
            if request.url.endswith("/token"):
                return json_response({"access_token": "t", "expires_in": 3600})
            return json_response({"ok": True})

        async def aclose(self):
            pass

    auth = ClientCredentialsAuth("https://id.test/token", "id", "secret")
    client = Client(auth, base_url="https://api.test", transport=Awaiting())
    clock = instant(client)
    waits = 0

    async def counted(seconds):
        nonlocal waits
        waits += 1
        if waits > 1000:
            raise AssertionError("the event loop never ran the task fetching the token")
        await clock.asleep(seconds)

    client._asleep = counted

    async def both():
        return await asyncio.gather(client.afetch("a"), client.afetch("b"))

    assert asyncio.run(both()) == [{"ok": True}, {"ok": True}]


def test_scrubber_hides_a_token_given_as_input_token():
    text = Scrubber().text(f"https://graph.test/debug_token?input_token={SECRET}&fields=a")
    assert text == f"https://graph.test/debug_token?input_token={REDACTED}&fields=a"
    scrubbed = Scrubber().request(Request.get("https://graph.test/debug_token", input_token=SECRET))
    assert scrubbed["params"] == {"input_token": REDACTED}


def test_cassette_files_are_stable_and_readable(tmp_path):
    path = record(
        tmp_path, [(Request.get("https://api.test/é"), json_response({"b": 1, "a": "é"}))]
    )
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    assert "é" in text
    assert text.index('"a"') < text.index('"b"')
    assert json.loads(text)["version"] == 1


# Half of an emoji, as an API sends it when it cuts text off in the middle of one.
CUT = "cut off \ud83d"


def test_cassettes_keep_text_cut_off_in_the_middle_of_an_emoji(tmp_path):
    body = {"text": CUT, "more": "é"}
    request = Request.get("https://api.test/posts")
    record(tmp_path, [(request, json_response({"text": "an earlier recording"}))])
    path = record(tmp_path, [(request, json_response(body))])
    assert "\\ud83d" in path.read_text(encoding="utf-8")
    cassette = Cassette.load(path)
    assert cassette.interactions[0]["response"]["json"] == body
    assert ReplayTransport(cassette).send(request).json() == body


def test_a_cassette_that_cannot_be_written_keeps_the_old_file(tmp_path, monkeypatch):
    path = record(tmp_path, [(Request.get("https://api.test/a"), json_response({"a": 1}))])
    before = path.read_bytes()

    def disk_full(self, target):
        raise OSError(errno.ENOSPC, "No space left on device")

    cassette = Cassette.load(path)
    cassette.interactions *= 2
    monkeypatch.setattr(Path, "replace", disk_full)
    with pytest.raises(OSError, match="No space"):
        cassette.save()
    assert path.read_bytes() == before
    assert list(path.parent.iterdir()) == [path]


def test_empty_values_under_sensitive_names_are_kept():
    assert Scrubber().value({"stream": {"key": "", "token": None, "secret": "x1"}}) == {
        "stream": {"key": "", "token": None, "secret": REDACTED}
    }


PEOPLE = Anonymiser(
    Rule(
        lambda item: "handle" in item,
        ids=["id"],
        handles=["handle"],
        names=["name"],
        text=["bio"],
        urls=["avatar"],
    ),
    Rule(
        lambda item: "text" in item and "author" in item, owner="author", ids=["id"], text=["text"]
    ),
)


def exchange(url, params=None, body=None, headers=None):
    request = {"method": "GET", "url": url}
    if params:
        request["params"] = params
    return {"request": request, "response": {"status": 200, "headers": headers or {}, "json": body}}


def person(id, handle, **more):
    return {"id": id, "handle": handle, "name": handle.title(), **more}


def anonymised(*interactions, anonymiser=PEOPLE):
    cassette = Recording("unused.json", json.loads(json.dumps(interactions)))
    anonymiser.cassette(cassette)
    assert cassette.anonymised
    return cassette.interactions


def test_anonymiser_replaces_people_the_test_did_not_ask_for():
    official = person("1001", "brand", bio="We make things.")
    stranger = person(
        "7735920001",
        "alice.example.social",
        bio="Write to alice@mail.example any time.",
        avatar="https://cdn.example/avatars/alice.png",
    )
    [first, second] = anonymised(
        exchange("https://api.example/users/brand", body=official),
        exchange(
            "https://api.example/users/1001/followers",
            body={"users": [stranger], "next": "7735920001"},
            headers={
                "link": '<https://api.example/users/1001/followers?after=7735920001>; rel="next"'
            },
        ),
    )
    assert first["response"]["json"] == official
    fake = second["response"]["json"]["users"][0]
    assert fake["id"] != "7735920001"
    assert len(fake["id"]) == 10
    assert fake["id"].isdigit()
    assert fake["handle"].startswith("user")
    assert fake["handle"].endswith(".example.social")
    assert fake["name"].startswith("Person ")
    assert "alice" not in json.dumps(second)
    assert fake["avatar"].startswith("https://example.com/anonymised/")
    assert fake["avatar"].endswith(".png")
    # The id is swapped wherever it appears, so a follow-up request still matches.
    assert second["response"]["json"]["next"] == fake["id"]
    assert fake["id"] in second["response"]["headers"]["link"]


def test_anonymiser_takes_text_cut_off_in_the_middle_of_an_emoji():
    stranger = person("7735920001", "alice.example.social", name=f"Alice {CUT}", bio=CUT)
    [interaction] = anonymised(exchange("https://api.example/followers", body=stranger))
    fake = interaction["response"]["json"]
    assert fake["name"].startswith("Person ")
    assert "\ud83d" not in fake["name"] + fake["bio"]


def test_anonymiser_swaps_ids_in_later_requests_and_keeps_their_form():
    stranger = person("did:plc:abcdef123456", "bob")
    post = {"id": "p-998877", "text": "A long post by Bob.", "author": stranger}
    [_, replies] = anonymised(
        exchange("https://api.example/search", {"q": "kittens"}, body=[post]),
        exchange(
            "https://api.example/replies",
            {"post": "p-998877", "author": "did:plc:abcdef123456"},
            body=[],
        ),
    )
    params = replies["request"]["params"]
    assert params["author"].startswith("did:plc:")
    assert params["author"] != "did:plc:abcdef123456"
    assert re.fullmatch(r"[a-z]-\d{6}", params["post"])
    assert params["post"] != "p-998877"


def test_anonymiser_keeps_the_posts_of_kept_people():
    official = person("1001", "brand")
    own = {"id": "500001", "text": "Our news.", "author": official}
    theirs = {"id": "500002", "text": "My reply.", "author": person("2002", "carol")}
    [listing] = anonymised(exchange("https://api.example/users/brand/feed", body=[own, theirs]))
    assert listing["response"]["json"][0] == own
    assert listing["response"]["json"][1]["text"] != "My reply."
    assert listing["response"]["json"][1]["author"]["handle"] != "carol"


def test_anonymiser_keeps_named_accounts_and_owners_of_kept_posts():
    official = person("1001", "brand")
    post = {"id": "500001", "text": "Our news.", "author": official}
    [by_id] = anonymised(exchange("https://api.example/posts/500001", body=post))
    assert by_id["response"]["json"] == post
    [context] = anonymised(
        exchange("https://api.example/posts/500009/context", body=[post]),
        anonymiser=Anonymiser(*PEOPLE.rules, keep=["@Brand"]),
    )
    assert context["response"]["json"] == [post]


def test_anonymiser_stand_ins_are_stable_and_lists_can_be_trimmed():
    rule = Rule(lambda item: "notes" in item, trim={"notes": 2})
    body = {"notes": [person(str(9000 + n), f"fan{n}") for n in range(5)]}
    first = anonymised(
        exchange("https://api.example/notes", body=body), anonymiser=Anonymiser(rule, *PEOPLE.rules)
    )
    again = anonymised(
        exchange("https://api.example/notes", body=body), anonymiser=Anonymiser(rule, *PEOPLE.rules)
    )
    assert first == again
    assert len(first[0]["response"]["json"]["notes"]) == 2


def test_anonymiser_swaps_an_id_whether_it_is_a_number_or_a_string():
    rule = Rule(lambda item: "by" in item, ids=["id"], handles=["by"])
    [listing] = anonymised(
        exchange(
            "https://api.example/search",
            {"q": "kittens"},
            body={"hits": [{"id": "4815162342", "by": "dana"}], "story_id": 4815162342},
        ),
        anonymiser=Anonymiser(rule),
    )
    body = listing["response"]["json"]
    assert body["story_id"] == int(body["hits"][0]["id"])
    assert body["story_id"] != 4815162342


@pytest.mark.parametrize(
    ("handle", "kept"),
    [
        ("dana@mastodon.example", "@mastodon.example"),
        ("dana.smith.bsky.social", ".bsky.social"),
        ("@dana.smith", ""),
        ("dana-smith.com", ""),
    ],
)
def test_stand_in_handles_keep_the_server_and_none_of_the_name(handle, kept):
    fake = _fake_handle(handle)
    assert fake.endswith(kept)
    assert "dana" not in fake
    assert "smith" not in fake


def test_anonymiser_details():
    assert _fake_url("https://dana-smith.example/me.jpg").startswith("https://example.com/")
    assert _fake_url("https://dana-smith.example/me.jpg").endswith(".jpg")
    assert _each_string(["https://a.test/1", 2], _fake_url)[0].startswith("https://example.com/")
    assert _scrub_emails("git@github.com:dana/repo.git") == "git@github.com:dana/repo.git"
    assert _scrub_emails("mail dana@mail.test.") == "mail someone@example.com."


# -- this suite's own cassettes ------------------------------------------------

SUITE = """
import os

import pytest

from socialreaper import HackerNews
from socialreaper.testing import MockTransport, json_response

from . import conftest
from .anonymiser import Anonymiser, Rule

ANONYMISE = Anonymiser(Rule(lambda item: "by" in item, names=["by"]))


@pytest.fixture
def hn(make_client, monkeypatch):
    real = MockTransport(lambda request: json_response({"id": 1, "by": "the API"}))
    monkeypatch.setattr(conftest, "HttpxTransport", lambda tls: real)
    return make_client(HackerNews, anonymise=ANONYMISE)


def test_item(hn):
    assert hn.item(1).first()["by"].startswith(os.environ["BY"])


def test_story(make_client):
    make_client(HackerNews)


def test_other():
    pytest.skip("another reason")
"""


@pytest.fixture
def suite(tmp_path):
    """Runs pytest on two tests that need a cassette, with this suite's conftest.py."""
    tests = tmp_path / "tests"
    tests.mkdir()
    for name in ("__init__.py", "anonymiser.py", "conftest.py"):
        shutil.copy(Path(__file__).with_name(name), tests)
    (tests / "test_suite.py").write_text(SUITE, encoding="utf-8")
    environ = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}

    def run(*options: str, by: str = "nobody") -> str:
        command = [sys.executable, "-m", "pytest", "-ra", "-p", "no:cacheprovider", *options]
        result = subprocess.run(  # noqa: S603 - runs this interpreter
            command,
            cwd=tmp_path,
            env={**environ, "BY": by},
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    return run


def test_recorded_tests_without_a_cassette_are_counted_in_one_line(suite):
    runs = [()]
    if importlib.util.find_spec("xdist"):
        runs.append(("-n", "2"))
    for options in runs:
        lines = [line for line in suite(*options).splitlines() if line.startswith("SKIPPED")]
        recorded, other = sorted(lines, key=lambda line: "another reason" in line)
        assert re.match(r"SKIPPED \[4\] tests.conftest\.py:1: no cassette for a recorded", recorded)
        assert "docs/development/index.md" in recorded
        assert re.match(r"SKIPPED \[1\] tests.test_suite\.py:\d+: another reason", other)


def test_a_recording_goes_before_the_cassette_written_by_hand_and_never_over_it(suite, tmp_path):
    byhand = tmp_path / "tests" / "handwritten" / "hackernews" / "test_item.json"
    recording = tmp_path / "tests" / "cassettes" / "hackernews" / "test_item.json"
    request = {"method": "GET", "url": "https://hacker-news.firebaseio.com/v0/item/1.json"}
    response = {"status": 200, "headers": {}, "json": {"id": 1, "by": "an invented name"}}
    byhand.parent.mkdir(parents=True)
    Cassette(byhand, [{"request": request, "response": response}], "Written by hand").save()
    before = byhand.read_bytes()
    test = "tests/test_suite.py::test_item"
    assert "2 passed" in suite(test, "--anonymise", by="an invented name")
    assert not recording.parent.exists()

    suite(f"{test}[sync]", "--record", by="the API")
    assert Recording.load(recording).anonymised
    assert "2 passed" in suite(test, by="Person ")
    assert byhand.read_bytes() == before
