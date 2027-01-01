"""Stack Exchange.

The first half replays recordings of the real API (``pytest --record -k
stackexchange`` makes them again). The people who asked, answered, commented
or edited, other than the ones the tests are about, are replaced with
stand-ins by ``ANONYMISE`` before a recording is saved, and so is what they
wrote. The second half uses hand-written responses for what cannot be
recorded on demand, with error bodies copied from the API.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import logging
from datetime import UTC, date, datetime

import httpx2
import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    Query,
    QuotaExceededError,
    RateLimitError,
    Request,
    ServerError,
)
from socialreaper.platforms.stackexchange import Answers, Questions, StackExchange, Users
from socialreaper.testing import MockTransport, instant, json_response
from socialreaper.transport import AsyncHttpxTransport, HttpxTransport

from .anonymiser import Anonymiser, Rule

# Stack Apps is the network's small site about the API itself. Questions 1 and
# 7 are its FAQ, written by Stack Exchange staff.
APPS = "stackapps"
DOCS = 1
LISTING = 7
ANSWER = 475
COMMUNITY = -1
FOUNDER = 4

API = "https://api.stackexchange.com/2.3/"


def _user(item) -> bool:
    return "user_type" in item and "display_name" in item


def _small_ids(item) -> bool:
    """Whether a user has an id under 1000, which a stand-in cannot safely replace.

    The anonymiser swaps an id that is a number wherever that number appears,
    as a count or a score too, and only swaps the digits inside a URL when
    there are four or more of them.
    """
    ids = (item.get("user_id"), item.get("account_id"))
    return any(isinstance(value, int) and value < 1000 for value in ids)


ANONYMISE = Anonymiser(
    # A user, whole or as the owner of a post. A website's address names its
    # owner even with the path replaced, so it is emptied.
    Rule(
        lambda item: _user(item) and not _small_ids(item),
        ids=["user_id", "account_id"],
        names=["display_name"],
        text=["about_me"],
        urls=["link", "profile_image"],
        clear=["location", "website_url"],
    ),
    # A user with a small id: the ids are emptied instead of swapped.
    Rule(
        _user,
        owner="user_id",
        names=["display_name"],
        text=["about_me"],
        urls=["link", "profile_image"],
        clear=["user_id", "account_id", "location", "website_url"],
    ),
    # A question, an answer or a comment.
    Rule(
        lambda item: "owner" in item,
        owner="owner.user_id",
        text=["title", "body", "body_markdown"],
        urls=["link", "share_link"],
    ),
    # A revision of a post, which belongs to whoever made it.
    Rule(
        lambda item: "revision_guid" in item,
        owner="user.user_id",
        text=["title", "body", "comment", "last_title", "last_body"],
    ),
    keep=[COMMUNITY, FOUNDER],
)


@pytest.fixture
def se(make_client) -> StackExchange:
    return make_client(StackExchange, anonymise=ANONYMISE, key="test-key")


def recorded(client: StackExchange) -> list[dict]:
    """The requests in the cassette a replayed test draws on."""
    return [i["request"] for i in client._transport.cassette.interactions]


def test_questions_by_tag(se, collect):
    questions = collect(se.questions(tagged="python", sort="votes", limit=2))
    assert len(questions) == 2
    assert all("python" in question["tags"] for question in questions)
    assert questions[0]["score"] >= questions[1]["score"]
    # The default filter is withbody.
    assert {"question_id", "title", "body", "owner", "link", "content_license"} <= questions[
        0
    ].keys()


def test_questions_follow_pages(se, collect):
    questions = collect(
        se.questions(
            site=APPS,
            tagged="support",
            sort="creation",
            order="asc",
            limit=3,
            params={"pagesize": 2, "filter": "default"},
        )
    )
    assert len({question["question_id"] for question in questions}) == 3
    dates = [question["creation_date"] for question in questions]
    assert dates == sorted(dates)
    assert all(question["link"].startswith("https://") for question in questions)
    assert "body" not in questions[0]


def test_question(se, first):
    question = first(se.question(DOCS, site=APPS))
    assert question["question_id"] == DOCS
    assert {"title", "body", "tags", "owner", "score", "creation_date"} <= question.keys()


def test_missing_question(se, first):
    with pytest.raises(NotFoundError, match="no such question"):
        first(se.question(999999999, site=APPS))
    # Lookups of several ids leave unknown ones out.
    assert first(se.questions([999999999], site=APPS)) is None


def test_question_edges_skip_the_lookup(se, collect, mode):
    question = se.question(DOCS, site=APPS)
    answers = collect(question.answers(sort="votes", limit=2))
    assert len(answers) == 2
    assert all(answer["question_id"] == DOCS for answer in answers)
    assert answers[0]["score"] >= answers[1]["score"]
    assert {"answer_id", "body", "owner", "is_accepted"} <= answers[0].keys()

    comments = collect(question.comments(limit=2))
    assert 0 < len(comments) <= 2
    assert all(comment["post_id"] == DOCS for comment in comments)
    assert {"comment_id", "body", "owner", "score"} <= comments[0].keys()

    revisions = collect(question.revisions(limit=2))
    assert len(revisions) == 2
    assert all(revision["post_id"] == DOCS for revision in revisions)
    assert {"revision_guid", "revision_type", "creation_date"} <= revisions[0].keys()

    if mode == "sync" and hasattr(se._transport, "cassette"):
        assert [request["url"].removeprefix(API) for request in recorded(se)] == [
            f"questions/{DOCS}/answers",
            f"questions/{DOCS}/comments",
            f"posts/{DOCS}/revisions",
        ]


def test_questions_chain_to_answers_in_one_request(se, collect, mode):
    answers = collect(
        se.questions(site=APPS, tagged="faq", sort="votes", limit=2)
        .answers(params={"pagesize": 2, "filter": "default"})
        .limit(2)
    )
    assert len(answers) == 2
    if mode == "sync" and hasattr(se._transport, "cassette"):
        listing, batch = recorded(se)
        assert listing["url"] == f"{API}questions"
        path = batch["url"].removeprefix(API)
        assert path.startswith("questions/")
        assert path.endswith("/answers")
        parents = path.split("/")[1].split(";")
        assert len(parents) == 2
        assert {str(answer["question_id"]) for answer in answers} <= set(parents)
        assert batch["params"]["site"] == APPS


def test_a_limit_per_question_asks_each_question(se, collect, mode):
    answers = collect(
        se.questions([DOCS, LISTING], site=APPS).answers(
            sort="votes", limit=1, params={"filter": "default"}
        )
    )
    assert [answer["question_id"] for answer in answers] == [DOCS, LISTING]
    if mode == "sync" and hasattr(se._transport, "cassette"):
        assert [request["url"].removeprefix(API) for request in recorded(se)] == [
            f"questions/{DOCS}/answers",
            f"questions/{LISTING}/answers",
        ]


def test_answers(se, collect):
    answers = collect(se.answers(site=APPS, sort="votes", limit=2, params={"filter": "default"}))
    assert len(answers) == 2
    assert answers[0]["score"] >= answers[1]["score"]
    assert {"answer_id", "question_id", "owner", "is_accepted"} <= answers[0].keys()


def test_answer_and_its_edges(se, first, collect):
    answer = first(se.answer(ANSWER, site=APPS))
    assert answer["answer_id"] == ANSWER
    assert answer["question_id"] == LISTING
    assert "body" in answer

    comments = collect(se.answer(ANSWER, site=APPS).comments(sort="votes", limit=2))
    assert len(comments) == 2
    assert all(comment["post_id"] == ANSWER for comment in comments)

    revisions = collect(se.answer(ANSWER, site=APPS).revisions(limit=2))
    assert 0 < len(revisions) <= 2
    assert all(revision["post_id"] == ANSWER for revision in revisions)


def test_users(se, collect, first):
    earliest = collect(se.users(site=APPS, sort="creation", order="asc", limit=2))
    assert len(earliest) == 2
    assert earliest[0]["creation_date"] <= earliest[1]["creation_date"]
    assert {"user_id", "display_name", "reputation", "link", "badge_counts"} <= earliest[0].keys()

    (community,) = collect(se.users([COMMUNITY], site=APPS))
    assert community["user_id"] == COMMUNITY

    assert first(se.user(COMMUNITY, site=APPS))["display_name"] == "Community"


def test_user_edges(se, collect):
    user = se.user(FOUNDER, site=APPS)

    questions = collect(user.questions(limit=2))
    assert 0 < len(questions) <= 2
    assert all(question["owner"]["user_id"] == FOUNDER for question in questions)

    answers = collect(user.answers(limit=2))
    assert 0 < len(answers) <= 2
    assert all(answer["owner"]["user_id"] == FOUNDER for answer in answers)

    comments = collect(user.comments(limit=2))
    assert 0 < len(comments) <= 2
    assert all(comment["owner"]["user_id"] == FOUNDER for comment in comments)

    badges = collect(user.badges(limit=2))
    assert 0 < len(badges) <= 2
    assert all(badge["user"]["user_id"] == FOUNDER for badge in badges)
    assert {"badge_id", "name", "rank"} <= badges[0].keys()

    tags = collect(user.tags(limit=2))
    assert 0 < len(tags) <= 2
    assert all(tag["user_id"] == FOUNDER for tag in tags)


def test_tags(se, collect):
    tags = collect(se.tags(site=APPS, limit=3))
    assert len(tags) == 3
    counts = [tag["count"] for tag in tags]
    assert counts == sorted(counts, reverse=True)
    assert {"name", "count", "is_required"} <= tags[0].keys()


def test_search(se, collect):
    questions = collect(
        se.search("oauth", site=APPS, tagged="support", limit=2, params={"filter": "default"})
    )
    assert len(questions) == 2
    assert all("support" in question["tags"] for question in questions)


def test_similar(se, collect):
    questions = collect(
        se.similar("How do I get an API key", site=APPS, limit=2, params={"filter": "default"})
    )
    assert len(questions) == 2
    assert {"question_id", "title", "link"} <= questions[0].keys()


def test_sites(se, collect):
    sites = collect(se.sites(limit=3))
    assert len(sites) == 3
    assert {"api_site_parameter", "name", "site_url", "site_type"} <= sites[0].keys()


def test_featured_unanswered_and_no_answers(se, collect):
    featured = collect(se.featured(limit=2, params={"filter": "default"}))
    assert 0 < len(featured) <= 2
    assert all("bounty_amount" in question for question in featured)

    unanswered = collect(se.unanswered(site=APPS, limit=2, params={"filter": "default"}))
    assert len(unanswered) == 2
    assert not any(question["is_answered"] for question in unanswered)

    bare = collect(se.no_answers(site=APPS, limit=2, params={"filter": "default"}))
    assert len(bare) == 2
    assert all(question["answer_count"] == 0 for question in bare)


def test_generic_calls(se, fetch, collect):
    # A raw call gets the client's site and filter.
    body = fetch(se, "info")
    assert body["items"][0]["total_questions"] > 1_000_000
    badges = collect(se.paginate("badges", params={"site": APPS, "pagesize": 2}, limit=3))
    assert len({badge["badge_id"] for badge in badges}) == 3


def test_resume_part_way_through(se):
    query = se.questions(
        site=APPS,
        tagged="support",
        sort="creation",
        order="asc",
        limit=4,
        params={"pagesize": 2, "filter": "default"},
    )
    iterator = iter(query)
    taken = [next(iterator)["question_id"] for _ in range(3)]
    checkpoint = iterator.checkpoint
    rest = [question["question_id"] for question in iterator]
    assert len(taken + rest) == 4
    assert [question["question_id"] for question in query.resume(checkpoint)] == rest


# -- hand-written responses ----------------------------------------------------


def page(*items: dict, more: bool = False, **extra) -> object:
    """A successful response as the API wraps it."""
    body = {"items": list(items), "has_more": more, "quota_max": 10000, "quota_remaining": 9990}
    return json_response({**body, **extra})


def error(error_id: int, name: str, message: str) -> object:
    """An error as the API sends it: always HTTP 400, with the real code in the body."""
    return json_response({"error_id": error_id, "error_message": message, "error_name": name}, 400)


def offline(*responses, key: str | None = "the-key", **options) -> tuple:
    transport = MockTransport(list(responses))
    client = StackExchange(key, transport=transport, min_interval=0, **options)
    instant(client)
    return client, transport


def paths(transport: MockTransport) -> list[str]:
    return [request.url.removeprefix(API) for request in transport.requests]


def sleeps(client: StackExchange) -> list[float]:
    return client._sleep.__self__.sleeps


def test_the_key_goes_in_the_query_string():
    client, transport = offline(page({"question_id": 1}))
    client.questions(tagged=["python", "pandas"], limit=5).collect()
    (request,) = transport.requests
    assert request.url == f"{API}questions"
    assert request.params == {
        "site": "stackoverflow",
        "pagesize": "5",
        "tagged": "python;pandas",
        "sort": "activity",
        "order": "desc",
        "filter": "withbody",
        "key": "the-key",
    }
    assert "Authorization" not in request.headers
    assert request.headers["User-Agent"].startswith("socialreaper/")


def test_an_empty_search_is_a_search_without_words():
    client, transport = offline(page(), page())
    for query in ("", None):
        client.search(query).collect()
    empty, none = transport.requests
    assert "q" not in empty.params
    assert empty == none


def test_no_key_is_needed():
    client, transport = offline(page(), key=None)
    assert client.questions().collect() == []
    assert "key" not in transport.requests[0].params

    transport = MockTransport([page(), page()])
    StackExchange.from_env(environ={}, transport=transport).sites().collect()
    assert "key" not in transport.requests[0].params
    environ = {"SOCIALREAPER_STACKEXCHANGE_KEY": "from-env"}
    StackExchange.from_env(environ=environ, transport=transport).sites().collect()
    assert transport.requests[1].params["key"] == "from-env"


def test_errors_do_not_show_the_key():
    client, _ = offline(error(400, "bad_parameter", "pagesize"))
    with pytest.raises(BadRequestError) as caught:
        client.questions(params={"pagesize": 101}).collect()
    assert "the-key" not in str(caught.value)
    assert "key" not in caught.value.request.params


def test_an_ignored_key_is_warned_about_once(caplog):
    anonymous = {"quota_max": 300, "quota_remaining": 298}
    client, _ = offline(page(**anonymous), page(**anonymous))
    with caplog.at_level(logging.WARNING, logger="socialreaper"):
        client.sites().collect()
        client.sites().collect()
    assert [record.getMessage() for record in caplog.records] == [
        "stackexchange: the daily quota is 300, as it is without a key, "
        "so the API seems to have ignored the key"
    ]
    assert (client.quota_max, client.quota_remaining) == (300, 298)


def test_no_warning_when_the_key_counts_or_there_is_none(caplog):
    with caplog.at_level(logging.WARNING, logger="socialreaper"):
        client, _ = offline(page())
        client.sites().collect()
        assert (client.quota_max, client.quota_remaining) == (10000, 9990)
        client, _ = offline(page(quota_max=300, quota_remaining=299), key=None)
        client.sites().collect()
    assert caplog.records == []


# Bodies and messages below were returned by the API on 2026-12-16.
@pytest.mark.parametrize(
    ("code", "name", "message", "expected"),
    [
        (400, "bad_parameter", "`key` doesn't match a known application", AuthenticationError),
        (402, "invalid_access_token", "does not exist", AuthenticationError),
        (401, "access_token_required", "This method requires identification", AuthenticationError),
        (400, "bad_parameter", "No site found for name `thissitedoesnotexist`", NotFoundError),
        (404, "no_method", "no method found with this name", NotFoundError),
        (400, "bad_parameter", "pagesize", BadRequestError),
        (403, "access_denied", "page above 25 requires access token or app key", ForbiddenError),
    ],
)
def test_errors_are_classified_by_error_id(code, name, message, expected):
    client, transport = offline(error(code, name, message))
    with pytest.raises(expected) as caught:
        client.fetch("questions")
    assert type(caught.value) is expected
    assert caught.value.status == 400
    assert caught.value.code == code
    assert caught.value.message == message
    assert len(transport.requests) == 1


def test_server_errors_are_retried():
    # In the shape that the API's /errors/{id} method simulates them.
    client, transport = offline(
        error(500, "internal_error", "simulated"),
        error(503, "temporarily_unavailable", "simulated"),
        page({"question_id": 1}),
    )
    assert client.questions().collect() == [{"question_id": 1}]
    assert len(transport.requests) == 3
    assert sleeps(client) == [1.0, 2.0]

    client, transport = offline(*[error(500, "internal_error", "simulated")] * 5)
    with pytest.raises(ServerError):
        client.questions().collect()


def test_a_throttle_violation_waits_and_tries_again():
    # This message is quoted in reports from users of the API.
    client, _ = offline(
        error(502, "throttle_violation", "Violation of backoff parameter"),
        page({"question_id": 1}),
    )
    assert client.questions().collect() == [{"question_id": 1}]
    assert sleeps(client) == [5.0]


def test_a_throttle_violation_that_states_a_wait():
    # The wording is from memory of older reports, not from a response seen in 2026.
    message = "too many requests from this IP, more requests available in 12 seconds"
    client, _ = offline(error(502, "throttle_violation", message), page())
    client.questions().collect()
    assert sleeps(client) == [12.0]

    client, _ = offline(error(502, "throttle_violation", message), max_wait=10)
    with pytest.raises(RateLimitError) as caught:
        client.questions().collect()
    assert not isinstance(caught.value, QuotaExceededError)
    assert caught.value.retry_after == 12.0


def test_a_spent_quota_is_not_waited_out():
    client, transport = offline(
        page({"question_id": 1}, more=True, quota_remaining=0),
        error(502, "throttle_violation", "Violation of backoff parameter"),
    )
    iterator = iter(client.questions())
    next(iterator)
    with pytest.raises(QuotaExceededError) as caught:
        next(iterator)
    assert caught.value.code == 502
    assert caught.value.checkpoint is not None
    assert sleeps(client) == []
    assert len(transport.requests) == 2

    # A client that has seen no quota yet goes by how long it is told to wait.
    message = "too many requests from this IP, more requests available in 40000 seconds"
    client, transport = offline(error(502, "throttle_violation", message))
    with pytest.raises(QuotaExceededError) as caught:
        client.questions().collect()
    assert caught.value.retry_after == 40000.0
    assert sleeps(client) == []


def test_a_short_stated_wait_is_throttling_even_after_the_quota_read_zero():
    # The quota renews each day, and the last figure read may be from before that.
    message = "too many requests from this IP, more requests available in 12 seconds"
    client, _ = offline(
        page({"question_id": 1}, more=True, quota_remaining=0),
        error(502, "throttle_violation", message),
        page({"question_id": 2}, quota_remaining=9999),
    )
    assert [q["question_id"] for q in client.questions()] == [1, 2]
    assert sleeps(client) == [12.0]
    assert client.quota_remaining == 9999


def test_backoff_holds_back_the_same_method_only():
    client, _ = offline(
        page({"question_id": 1}, backoff=10),
        page({"answer_id": 2}),
        page({"question_id": 3}),
    )
    client.questions().collect()
    client.answers().collect()
    assert sleeps(client) == []
    client.questions(tagged="python").collect()
    assert sleeps(client) == [11.0]


def test_a_method_is_one_bucket_whatever_its_ids():
    client, _ = offline()
    bucket = client._bucket
    assert bucket(Request.get("questions/1;2;3/answers")) == "questions/{}/answers"
    assert bucket(Request.get(f"{API}questions/99/answers")) == "questions/{}/answers"
    assert bucket(Request.get("users/-1")) == "users/{}"
    assert bucket(Request.get("questions")) == "questions"
    assert bucket(Request.get("https://example.com/questions/1")) == ""


def test_pages_are_followed_until_has_more_is_false():
    client, transport = offline(
        page({"question_id": 1}, {"question_id": 2}, more=True),
        page({"question_id": 3}, more=True),
        page({"question_id": 4}),
    )
    assert [q["question_id"] for q in client.questions()] == [1, 2, 3, 4]
    assert [request.params.get("page") for request in transport.requests] == [None, "2", "3"]
    assert {request.params["pagesize"] for request in transport.requests} == {"100"}


def test_an_empty_page_ends_the_list_even_if_it_claims_more():
    client, transport = offline(page({"question_id": 1}, more=True), page(more=True))
    assert len(client.questions().collect()) == 1
    assert len(transport.requests) == 2


def test_the_page_size_follows_the_limit():
    client, transport = offline(page(), page(), page())
    client.questions(limit=3).collect()
    client.questions(limit=250).collect()
    client.questions(limit=250, params={"pagesize": 7}).collect()
    assert [request.params["pagesize"] for request in transport.requests] == ["3", "100", "7"]


def test_the_page_size_follows_the_client():
    client, transport = offline(*[page() for _ in range(7)], page_size=30)
    client.questions().collect()
    client.questions(limit=10).collect()
    client.users().collect()
    # Lookups by id ask for the ids a page at a time, each page exactly full.
    client.questions(range(50)).collect()
    client.page_size = 500
    client.questions().collect()
    client.questions(limit=250).collect()
    sizes = [request.params["pagesize"] for request in transport.requests]
    assert sizes == ["30", "10", "30", "30", "20", "100", "100"]
    counts = [len(path.split("/")[1].split(";")) for path in paths(transport)[3:5]]
    assert counts == [30, 20]


@pytest.mark.parametrize(("before", "after"), [(1, 2), (2, 1), (3, 2), (None, 2), (2, None)])
@pytest.mark.parametrize("taken", [1, 3])
def test_a_lookup_by_ids_resumes_under_another_page_size(tmp_path, before, after, taken):
    def answer(request):
        ids = request.url.removeprefix(API).split("/")[1].split(";")
        return page(*[{"question_id": int(found)} for found in ids])

    def run(page_size: int | None, take: int | None = None) -> list[int]:
        transport = MockTransport(answer)
        client = StackExchange(None, transport=transport, min_interval=0, page_size=page_size)
        iterator = iter(client.questions([1, 2, 3, 4]).resumable(tmp_path / "progress.json"))
        found = [question["question_id"] for question in itertools.islice(iterator, take)]
        iterator.save_checkpoint()
        requests.append(paths(transport))
        return found

    requests: list[list[str]] = []
    first = run(before, taken)
    assert first == [1, 2, 3, 4][:taken]
    assert first + run(after) == [1, 2, 3, 4]
    if (before, after, taken) == (2, 1, 1):
        # What is left of the request the first run stopped in, then the rest,
        # split by the new page size.
        assert requests[1] == ["questions/2", "questions/3", "questions/4"]


def test_lookups_are_split_into_requests_of_100():
    client, transport = offline(page(), page(), page())
    client.questions(range(250)).collect()
    counts = [len(path.split("/")[1].split(";")) for path in paths(transport)]
    assert counts == [100, 100, 50]
    assert [request.params["pagesize"] for request in transport.requests] == ["100", "100", "50"]


def test_edges_batch_their_parents_unless_there_is_a_limit():
    client, transport = offline(page({"answer_id": 9, "question_id": 2}))
    client.questions([1, 2, 3]).answers().collect()
    assert paths(transport) == ["questions/1;2;3/answers"]
    assert transport.requests[0].params["pagesize"] == "100"

    client, transport = offline(page(), page(), page())
    client.questions([1, 2, 3]).answers(limit=2).collect()
    assert paths(transport) == ["questions/1/answers", "questions/2/answers", "questions/3/answers"]
    assert {request.params["pagesize"] for request in transport.requests} == {"2"}


def test_edges_take_their_ids_from_the_items():
    client, transport = offline(
        page({"user_id": 7}, {"user_id": 8}, {"user_id": 7}, {"display_name": "gone"}),
        page({"badge_id": 1}),
    )
    assert client.users(limit=4).badges().collect() == [{"badge_id": 1}]
    assert paths(transport) == ["users", "users/7;8/badges"]

    client, transport = offline(
        page({"question_id": 5, "accepted_answer_id": 6}),
        page({"answer_id": 6, "question_id": 5}),
        page({"comment_id": 1, "post_id": 6}),
    )
    comments = client.search("how", limit=1).answers().comments().collect()
    assert comments == [{"comment_id": 1, "post_id": 6}]
    assert paths(transport) == ["search/advanced", "questions/5/answers", "answers/6/comments"]

    # Parents without an id cost no request.
    client, transport = offline(page({"display_name": "gone"}))
    assert client.users().answers().collect() == []
    assert paths(transport) == ["users"]


def test_every_edge_has_its_own_method():
    client, transport = offline(*[page() for _ in range(10)])
    question, answer, user = client.question(1), client.answer(2), client.user(3)
    edges = [
        question.answers(),
        question.comments(),
        question.revisions(),
        answer.comments(),
        answer.revisions(),
        user.questions(),
        user.answers(),
        user.comments(),
        user.badges(),
        user.tags(),
    ]
    for edge in edges:
        edge.collect()
    assert paths(transport) == [
        "questions/1/answers",
        "questions/1/comments",
        "posts/1/revisions",
        "answers/2/comments",
        "posts/2/revisions",
        "users/3/questions",
        "users/3/answers",
        "users/3/comments",
        "users/3/badges",
        "users/3/tags",
    ]


def test_edges_ask_the_site_their_parents_came_from():
    client, transport = offline(
        page({"question_id": 1}), page({"answer_id": 2}), page({"comment_id": 3})
    )
    client.questions(site="superuser").limit(1).answers().comments().collect()
    assert [request.params["site"] for request in transport.requests] == ["superuser"] * 3

    client, transport = offline(page(), site="math")
    client.user(5).tags().collect()
    assert transport.requests[0].params["site"] == "math"


def test_the_filter_can_be_set_on_the_client_or_the_call():
    client, transport = offline(page(), page(), filter="!abc")
    client.questions().collect()
    client.questions(params={"filter": "default"}).collect()
    assert [request.params["filter"] for request in transport.requests] == ["!abc", "default"]

    client, transport = offline(page(), filter=None)
    client.questions().collect()
    assert "filter" not in transport.requests[0].params


def test_a_query_string_in_a_path_is_sent_with_the_site_filter_and_key(mode):
    sent: list[str] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        sent.append(str(request.url))
        return httpx2.Response(200, json={"items": [{"question_id": 1}], "has_more": False})

    mock = httpx2.MockTransport(handle)
    if mode == "sync":
        transport = HttpxTransport(httpx2.Client(transport=mock))
    else:
        transport = AsyncHttpxTransport(httpx2.AsyncClient(transport=mock))
    client = StackExchange("the-key", transport=transport, min_interval=0)
    instant(client)
    if mode == "sync":
        client.fetch("questions?tagged=python&sort=votes")
    else:
        asyncio.run(client.afetch("questions?tagged=python&sort=votes"))
    assert sent == [
        f"{API}questions?tagged=python&sort=votes&filter=withbody&site=stackoverflow&key=the-key"
    ]


def test_raw_calls_get_the_site_only_where_the_method_takes_one():
    client, transport = offline(*[page() for _ in range(4)], site="askubuntu")
    client.fetch("info")
    client.fetch("sites")
    client.fetch("users/1/associated")
    client.paginate("questions/featured", params={"site": "math"}).collect()
    sites = [request.params.get("site") for request in transport.requests]
    assert sites == ["askubuntu", None, None, "math"]
    assert all(request.params["filter"] == "withbody" for request in transport.requests)


def test_every_date_range_is_sent_under_the_apis_names():
    client, transport = offline(*[page() for _ in range(19)])
    for start in (client, client.question(1), client.answer(1), client.user(1)):
        for name, step in inspect.getmembers(type(start), inspect.isfunction):
            if "since" in inspect.signature(step).parameters:
                given = ("How do I get a key",) if name == "similar" else ()
                getattr(start, name)(*given, since="2026-01-01", until=date(2026, 1, 2)).collect()
    assert len(transport.requests) == 19
    for request in transport.requests:
        assert (request.params["fromdate"], request.params["todate"]) == (
            "1767225600",
            "1767312000",
        )
        assert request.params.keys().isdisjoint({"since", "until"})


def test_one_end_of_a_range_of_tags_is_not_taken_for_the_other():
    # The API answers a request with one date from its cache, whichever end the date was.
    answers: dict[str, object] = {}

    def answer(request):
        dates = [request.params[name] for name in ("fromdate", "todate") if name in request.params]
        made = page({"name": "older" if "todate" in request.params else "newer", "count": 1})
        return answers.setdefault("+".join(dates), made)

    client = StackExchange(transport=MockTransport(answer), min_interval=0)
    instant(client)
    tags = client.user(1).tags
    assert [tag["name"] for tag in tags(since="2026-01-01")] == ["newer"]
    assert [tag["name"] for tag in tags(until="2026-01-01")] == ["older"]
    assert tags(until="2026-01-01", params={"fromdate": 5}).first() == {"name": "older", "count": 1}
    assert client._transport.requests[-1].params["fromdate"] == "5"


def test_times_become_seconds_since_1970():
    client, transport = offline(page(), page(), page())
    client.questions(
        sort="creation",
        since=datetime(2026, 1, 1, tzinfo=UTC),
        until=date(2026, 1, 2),
        min=datetime(2026, 1, 1, 12),
        max=1767312000,
    ).collect()
    params = transport.requests[0].params
    assert (params["fromdate"], params["todate"]) == ("1767225600", "1767312000")
    assert (params["min"], params["max"]) == ("1767268800", "1767312000")

    client.answers(sort="votes", since="2026-01-01", until="1767312000", min=10).collect()
    params = transport.requests[1].params
    assert (params["fromdate"], params["todate"], params["min"]) == (
        "1767225600",
        "1767312000",
        "10",
    )

    # As time.time() and datetime.timestamp() give them.
    client.questions(sort="activity", min=1767225600.9, max=1767312000.5).collect()
    params = transport.requests[2].params
    assert (params["min"], params["max"]) == ("1767225600", "1767312000")


def test_search_parameters():
    client, transport = offline(page(), page(), page())
    client.search(
        "access token",
        tagged=["oauth", "api"],
        nottagged="bug",
        accepted=True,
        closed=False,
        answers=1,
        user=4,
    ).collect()
    assert paths(transport) == ["search/advanced"]
    params = transport.requests[0].params
    assert params["q"] == "access token"
    assert (params["tagged"], params["nottagged"]) == ("oauth;api", "bug")
    assert (params["accepted"], params["closed"]) == ("True", "False")
    assert (params["answers"], params["user"], params["sort"]) == ("1", "4", "relevance")

    client.search(tagged="python", params={"wiki": "True"}).collect()
    params = transport.requests[1].params
    assert (params["sort"], params["wiki"]) == ("activity", "True")
    assert "q" not in params

    client.similar("How do I get a key", tagged="api").collect()
    assert paths(transport)[2] == "similar"
    assert transport.requests[2].params["title"] == "How do I get a key"


def test_a_single_lookup_that_finds_nothing_is_not_found():
    for query in (
        lambda client: client.question(1),
        lambda client: client.answer(1),
        lambda client: client.user(1),
    ):
        client, _ = offline(page())
        with pytest.raises(NotFoundError, match=r"no such (question|answer|user)"):
            query(client).collect()
    client, _ = offline(page())
    assert client.users([1, 2]).collect() == []
    # No ids, no request.
    client, transport = offline()
    assert client.answers([]).collect() == []
    assert transport.requests == []


def test_a_page_from_the_cdn_is_classified_by_its_status():
    blocked = json_response(text="<html><title>Attention Required!</title></html>", status=403)
    client, _ = offline(blocked)
    with pytest.raises(ForbiddenError):
        client.questions().collect()


def test_arguments_that_do_not_go_together():
    client, _ = offline()
    with pytest.raises(ConfigurationError):
        client.questions([1], tagged="python")
    with pytest.raises(ConfigurationError):
        client.users([1], inname="jeff")


def test_a_limit_on_a_lookup_by_ids():
    client, transport = offline(
        page({"question_id": 1}, {"question_id": 2}, {"question_id": 3}), page()
    )
    query = client.questions([1, 2, 3], limit=2)
    assert [q["question_id"] for q in query] == [1, 2]
    # The edges then follow the questions that came back, not the ids asked for.
    client, transport = offline(page({"question_id": 1}, {"question_id": 2}), page())
    client.questions([1, 2, 3], limit=1).answers().collect()
    assert paths(transport) == ["questions/1;2;3", "questions/1/answers"]


def test_ids_stay_one_segment_of_the_path_on_their_edges_too():
    client, transport = offline(*[page({"question_id": 1}) for _ in range(6)])
    client.question("123/answers").collect()
    client.question("123/answers").answers().collect()
    client.questions(["1", "../users/2"]).collect()
    client.answer("5?x").comments().collect()
    client.user("../questions").collect()
    # Semicolons separate ids, and a string of several still asks for each.
    client.user("7;8").badges().collect()
    assert paths(transport) == [
        "questions/123%2Fanswers",
        "questions/123%2Fanswers/answers",
        "questions/1;..%2Fusers%2F2",
        "answers/5%3Fx/comments",
        "users/..%2Fquestions",
        "users/7;8/badges",
    ]


def test_a_lookup_by_ids_that_narrows_them_is_asked_before_its_edges():
    client, transport = offline(page({"question_id": 1}), page({"answer_id": 10}))
    answers = client.questions([1, 2, 3], sort="votes", min=10).answers().collect()
    assert answers == [{"answer_id": 10}]
    assert paths(transport) == ["questions/1;2;3", "questions/1/answers"]
    assert transport.requests[0].params["min"] == "10"

    for narrowed in (
        lambda client: client.answers([5, 6], since="2026-01-01").comments(),
        lambda client: client.users([7, 8], until=1767312000).badges(),
        lambda client: client.questions([1, 2], sort="creation", max=date(2026, 1, 1)).answers(),
    ):
        client, transport = offline(page(), page())
        narrowed(client).collect()
        assert len(transport.requests) == 1
        assert ";" in paths(transport)[0]

    # Sorting alone leaves the ids as they are, so the edge goes straight to them.
    client, transport = offline(page())
    client.questions([1, 2], sort="votes", order="asc").answers().collect()
    assert paths(transport) == ["questions/1;2/answers"]


def test_min_and_max_given_as_text_are_times_under_a_date_sort():
    client, transport = offline(*[page() for _ in range(6)])
    client.questions(sort="creation", min="2026-01-01", max="2026-01-02T00:00:00Z").collect()
    client.answers(sort="activity", min="2026-01-01").collect()
    client.users(sort="modified", max="2026-01-02").collect()
    client.tags(sort="activity", min="1767225600").collect()
    client.questions(sort="votes", min="10").collect()
    client.users(sort="name", min="a", max="m").collect()
    sent = [(r.params.get("min"), r.params.get("max")) for r in transport.requests]
    assert sent == [
        ("1767225600", "1767312000"),
        ("1767225600", None),
        (None, "1767312000"),
        ("1767225600", None),
        ("10", None),
        ("a", "m"),
    ]


def test_a_backoff_holds_the_method_back_without_reporting_requests_left():
    client, _ = offline(page(backoff=10), page())
    client.tags(limit=1).collect()
    assert client.stats.remaining is None
    client.tags(limit=1).collect()
    assert sleeps(client) == [11.0]


def test_query_types():
    client = StackExchange()
    assert isinstance(client.questions(), Questions)
    assert isinstance(client.question(1), Questions)
    assert isinstance(client.featured(), Questions)
    assert isinstance(client.unanswered(), Questions)
    assert isinstance(client.no_answers(), Questions)
    assert isinstance(client.search("x"), Questions)
    assert isinstance(client.similar("x"), Questions)
    assert isinstance(client.answers(), Answers)
    assert isinstance(client.answer(1), Answers)
    assert isinstance(client.users(), Users)
    assert isinstance(client.user(1), Users)
    assert isinstance(client.question(1).answers(), Answers)
    assert isinstance(client.user(1).questions(), Questions)
    assert isinstance(client.user(1).answers().comments(), Query)
    assert isinstance(client.tags(), Query)
    assert isinstance(client.sites(), Query)
