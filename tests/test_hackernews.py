"""Hacker News.

The first half replays recordings of the real APIs (``pytest --record -k
hackernews`` makes them again). Everyone on Hacker News is a member of the
public, so ``ANONYMISE`` replaces the people in a recording with stand-ins
before it is saved. Only Jessica Livingston's account ``jl``, the example user
of the official API's documentation, and her stories are kept.

The second half uses hand-written responses for errors, throttling and the
quirks the module handles.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest

from socialreaper import BadRequestError, ConfigurationError, NotFoundError, Query, Request
from socialreaper.platforms.hackernews import (
    SEARCH_INTERVAL,
    HackerNews,
    Items,
    Users,
    _Walk,
)
from socialreaper.query import Limited
from socialreaper.testing import Anonymiser, MockTransport, Rule, instant, json_response
from socialreaper.transport import HttpxTransport

FIREBASE = "https://hacker-news.firebaseio.com/v0"
SEARCH = "https://hn.algolia.com/api/v1"

#: Jessica Livingston, a founder of Y Combinator.
JL = "jl"
#: One of her stories, with seven comments two levels deep.
STORY = 1809010
#: Another of her stories.
OTHER_STORY = 2482737
#: A deleted comment, which names no one.
DELETED = 50907543
MISSING = 99999999999
NO_SUCH_USER = "socialreaper_no_such_user_x9"

ANONYMISE = Anonymiser(
    Rule(  # an item from the official API
        lambda item: "type" in item and "time" in item,
        ids=["id", "by"],
        text=["text", "title"],
        urls=["url"],
    ),
    Rule(  # a story in search results, whose story_id is its own id
        lambda item: "objectID" in item and str(item.get("story_id")) == item["objectID"],
        ids=["objectID", "story_id", "author"],
        text=["title", "story_text"],
        urls=["url"],
        clear=["_highlightResult", "_tags", "children"],
    ),
    Rule(  # any other search result
        lambda item: "objectID" in item,
        ids=["objectID", "author"],
        text=["title", "story_text", "comment_text"],
        urls=["url"],
        clear=["_highlightResult", "_tags", "children"],
    ),
    Rule(  # an item in a thread from the search API
        lambda item: "created_at_i" in item and "parent_id" in item,
        ids=["id", "author"],
        text=["text", "title"],
        urls=["url"],
    ),
    Rule(  # a profile from the official API
        lambda item: "karma" in item and "created" in item,
        ids=["id"],
        text=["about"],
        clear=["submitted"],
        trim={"submitted": 10},
    ),
    keep=[JL, STORY],
)


@pytest.fixture
def hn(make_client) -> HackerNews:
    return make_client(HackerNews, anonymise=ANONYMISE)


def recorded(client: HackerNews, path: str) -> list[dict]:
    """The parameters of the requests in the client's cassette whose URL ends with ``path``."""
    cassette = client._transport.cassette
    return [
        i["request"].get("params", {})
        for i in cassette.interactions
        if i["request"]["url"].endswith(path)
    ]


def thread_order(root: dict, comments: list[dict]) -> list[Any]:
    """The ids of ``comments`` in the order a depth-first walk of the ``kids`` lists gives."""
    by_id = {comment["id"]: comment for comment in comments}
    order = []
    stack = list(reversed(root.get("kids") or []))
    while stack:
        found = by_id.get(stack.pop())
        if found is not None:
            order.append(found["id"])
            stack.extend(reversed(found.get("kids") or []))
    return order


def epoch(year: int) -> int:
    return int(datetime(year, 1, 1, tzinfo=UTC).timestamp())


def test_item(hn, first):
    story = first(hn.item(STORY))
    assert story["id"] == STORY
    assert story["by"] == JL
    assert story["type"] == "story"
    assert story["descendants"] == 7
    assert {"title", "url", "time", "score", "kids"} <= story.keys()


def test_items_leave_out_missing_ones(hn, first, collect):
    items = collect(hn.items([STORY, MISSING, OTHER_STORY]))
    assert [item["id"] for item in items] == [STORY, OTHER_STORY]
    with pytest.raises(NotFoundError, match="no such item"):
        first(hn.item(MISSING))


def test_a_deleted_item_is_kept(hn, first):
    deleted = first(hn.item(DELETED))
    assert deleted["deleted"] is True
    assert deleted["type"] == "comment"
    assert "by" not in deleted
    assert "text" not in deleted


def test_user_and_submissions(hn, first, collect):
    user = first(hn.user(JL))
    assert user["id"] == JL
    assert {"created", "karma", "about", "submitted"} <= user.keys()
    submissions = collect(hn.user(JL).submissions(limit=3))
    assert [item["id"] for item in submissions] == user["submitted"][:3]
    assert all(item["by"] == JL for item in submissions)


def test_missing_user(hn, first):
    with pytest.raises(NotFoundError, match="no such user"):
        first(hn.user(NO_SUCH_USER))


def test_comments_come_in_thread_order(hn, first, collect):
    story = first(hn.item(STORY))
    comments = collect(hn.item(STORY).comments())
    assert len(comments) == story["descendants"]
    assert [comment["id"] for comment in comments] == thread_order(story, comments)
    assert all(comment["type"] == "comment" for comment in comments)
    assert {"by", "text", "time", "parent"} <= comments[0].keys()


def test_comments_limit_and_direct_replies(hn, first, collect):
    story = first(hn.item(STORY))
    assert len(collect(hn.item(STORY).comments(limit=2))) == 2
    direct = collect(hn.item(STORY).comments(direct=True))
    assert [comment["id"] for comment in direct] == story["kids"]
    assert all(comment["parent"] == STORY for comment in direct)


def test_thread_from_the_search_api(hn, collect):
    comments = collect(hn.item(STORY).comments())
    thread = collect(hn.item(STORY).conversation())
    assert {comment["id"] for comment in thread} == {comment["id"] for comment in comments}
    assert all(comment["story_id"] == STORY for comment in thread)
    by_id = {comment["id"]: comment for comment in thread}
    for comment in thread:
        assert {"author", "text", "created_at_i", "parent_id"} <= comment.keys()
        assert all(by_id[child]["parent_id"] == comment["id"] for child in comment["children"])


def test_front_page_stories_and_their_comments(hn, collect):
    comments = collect(hn.top(limit=2).comments(limit=2).with_parent("story"))
    assert 0 < len(comments) <= 4
    stories = {comment["story"] for comment in comments}
    assert len(stories) <= 2
    for story in stories:
        first_comment = next(comment for comment in comments if comment["story"] == story)
        assert first_comment["parent"] == story


def test_story_lists(hn, collect):
    for method, kinds in (
        (hn.new, {"story", "poll"}),
        (hn.best, {"story", "poll"}),
        (hn.ask, {"story"}),
        (hn.show, {"story"}),
        (hn.jobs, {"job"}),
    ):
        (item,) = collect(method(limit=1))
        assert item["type"] in kinds


def test_search_follows_pages(hn, collect):
    hn.page_size = 2
    hits = collect(hn.search("dropbox", tags="story", limit=5))
    assert len(hits) == 5
    assert len({hit["objectID"] for hit in hits}) == 5
    assert all({"author", "created_at_i", "points", "num_comments"} <= hit.keys() for hit in hits)
    if hasattr(hn._transport, "cassette"):
        pages = [params.get("page") for params in recorded(hn, "/search")]
        assert pages == [None, "1", "2"]


def test_search_by_date_in_a_period(hn, collect):
    hn.page_size = 2
    hits = collect(
        hn.search(
            author=JL,
            tags="story",
            sort="date",
            since="2010-01-01",
            until=date(2011, 1, 1),
            limit=4,
        )
    )
    assert len(hits) == 4
    times = [hit["created_at_i"] for hit in hits]
    assert times == sorted(times, reverse=True)
    assert all(epoch(2010) <= time < epoch(2011) for time in times)
    assert all(hit["author"] == JL for hit in hits)


def test_search_for_the_comments_on_a_story(hn, collect):
    hits = collect(hn.search(story=STORY, tags="comment", sort="date"))
    assert len(hits) == 7
    assert all(hit["story_id"] == STORY for hit in hits)
    assert all("comment_text" in hit for hit in hits)


def test_search_results_chain_to_comments_and_authors(hn, collect):
    stories = hn.search("Startup School 2010 Talks", tags=["story", f"author_{JL}"], limit=1)
    comments = collect(stories.comments(limit=3))
    assert len(comments) == 3
    assert comments[0]["parent"] == STORY
    authors = collect(stories.comments(limit=3).authors())
    assert 0 < len(authors) <= 3
    assert all({"id", "created", "karma"} <= user.keys() for user in authors)


def test_generic_calls(hn, fetch, collect):
    assert isinstance(fetch(hn, "maxitem"), int)
    hits = collect(
        hn.paginate(
            "search_by_date", params={"tags": f"story,author_{JL}", "hitsPerPage": 2}, limit=3
        )
    )
    assert len(hits) == 3
    assert all(hit["author"] == JL for hit in hits)


def test_resume_part_way_through(hn):
    query = hn.item(STORY).comments(limit=5)
    everything = [comment["id"] for comment in query]
    iterator = iter(query)
    taken = [next(iterator)["id"] for _ in range(3)]
    rest = [comment["id"] for comment in query.resume(iterator.checkpoint)]
    assert len(everything) == 5
    assert taken + rest == everything


# -- hand-written responses ----------------------------------------------------


def offline(*responses: Any, **options: Any) -> tuple[HackerNews, MockTransport]:
    transport = MockTransport(list(responses))
    options.setdefault("search_interval", 0)
    client = HackerNews(transport=transport, **options)
    instant(client)
    return client, transport


def routed(answers: dict[str, Any], **options: Any) -> tuple[HackerNews, MockTransport]:
    """A client whose requests are answered by path, after the API's address."""

    def answer(request: Request):
        path = request.url.removeprefix(f"{FIREBASE}/").removeprefix(f"{SEARCH}/")
        return answers[path]

    transport = MockTransport(answer)
    options.setdefault("search_interval", 0)
    client = HackerNews(transport=transport, **options)
    instant(client)
    return client, transport


def paths(transport: MockTransport) -> list[str]:
    return [
        request.url.removeprefix(f"{FIREBASE}/").removeprefix(f"{SEARCH}/")
        for request in transport.requests
    ]


def comment(id: int, **fields: Any) -> Any:
    return json_response({"id": id, "type": "comment", "time": 1, **fields})


def hits(count: int, newest: int, *, start: int = 0) -> list[dict]:
    """Search hits a second apart, newest first."""
    return [
        {"objectID": str(start + number), "created_at_i": newest - number}
        for number in range(count)
    ]


def results(items: list[dict], *, page: int = 0, size: int = 1000, total: int = 0) -> Any:
    pages = -(-min(total, 1000) // size)
    body = {"hits": items, "page": page, "hitsPerPage": size, "nbPages": pages, "nbHits": total}
    return json_response(body)


def test_requests_go_to_the_right_api():
    client, transport = offline(
        comment(1),
        json_response({"hits": []}),
        json_response(50933717),
        json_response({"id": 1, "children": []}),
    )
    client.item(1).collect()
    client.search("rust", limit=5).collect()
    assert client.fetch("maxitem") == 50933717
    client.fetch("items/1")
    assert [request.url for request in transport.requests] == [
        f"{FIREBASE}/item/1.json",
        f"{SEARCH}/search",
        f"{FIREBASE}/maxitem.json",
        f"{SEARCH}/items/1",
    ]
    assert transport.requests[1].params == {"query": "rust", "hitsPerPage": "5"}
    assert not any("Authorization" in request.headers for request in transport.requests)


def test_no_credentials_are_needed():
    assert isinstance(HackerNews.from_env(environ={}), HackerNews)


def test_search_keywords_become_tags_and_numeric_filters():
    client, transport = offline(json_response({"hits": []}), json_response({"hits": []}))
    client.search(
        sort="date",
        tags="story",
        author="pg",
        story=8863,
        since=date(2026, 1, 1),
        until="2026-02-01T00:00:00Z",
        min_points=100,
        min_comments=10,
        numeric_filters="points<1000",
    ).collect()
    request = transport.requests[0]
    assert request.url == f"{SEARCH}/search_by_date"
    assert request.params == {
        "tags": "story,author_pg,story_8863",
        "numericFilters": "points<1000,created_at_i>=1767225600,created_at_i<1769904000,"
        "points>=100,num_comments>=10",
        "hitsPerPage": "1000",
    }
    client.search("rust", tags=["story", "show_hn"], since=1767225600, hitsPerPage=50).collect()
    assert transport.requests[1].params == {
        "query": "rust",
        "tags": "story,show_hn",
        "numericFilters": "created_at_i>=1767225600",
        "hitsPerPage": "50",
    }


def test_the_page_size_follows_the_client():
    client, transport = offline(*[json_response({"hits": []}) for _ in range(3)], page_size=100)
    client.search("rust").collect()
    client.search("rust", limit=20).collect()
    client.page_size = None
    client.search("rust", limit=2000).collect()
    sizes = [request.params["hitsPerPage"] for request in transport.requests]
    assert sizes == ["100", "20", "1000"]


def test_search_arguments_are_checked():
    client, transport = offline()
    with pytest.raises(ConfigurationError):
        client.search("rust", sort="top")
    with pytest.raises(ConfigurationError):
        client.search("rust", since="last week")
    assert transport.requests == []


def test_a_relevance_search_stops_at_the_cap_with_a_warning(caplog):
    client, transport = offline(
        results(hits(500, 2_000_000), size=500, total=5000),
        results(hits(500, 1_999_500, start=500), page=1, size=500, total=5000),
        page_size=500,
    )
    iterator = iter(client.search("x"))
    assert len(list(iterator)) == 1000
    assert [request.params.get("page") for request in transport.requests] == [None, "1"]
    assert iterator.ended == "cap"
    [message] = caplog.messages
    assert message.startswith(
        "hackernews: a search ends at its first 1,000 hits, and 5,000 match; sort it by date, or "
        "split it into periods, to get the rest [GET search?query=x&"
    )


def test_a_search_has_no_warning_where_it_gives_every_hit(caplog):
    client, _ = offline(results(hits(1000, 2_000_000), total=1000))
    iterator = iter(client.search("x"))
    assert len(list(iterator)) == 1000
    assert (iterator.ended, caplog.messages) == ("complete", [])


def test_a_search_by_date_without_the_dates_stops_at_the_cap(caplog):
    # It goes on past the cap by the time of the last hit.
    found = [{"objectID": str(n)} for n in range(1000)]
    page = results(found, total=2345)
    body = {**page.json(), "exhaustiveNbHits": False}
    client, _ = offline(json_response(body))
    iterator = iter(client.paginate("search_by_date", params={"attributesToRetrieve": "title"}))
    assert len(list(iterator)) == 1000
    assert iterator.ended == "cap"
    assert "about 2,345 match; without created_at_i in the hits" in caplog.text


def test_a_search_by_date_carries_on_past_the_cap():
    # Each search ends with two hits in the same second. They are left out
    # there and come first in the next search, so none is lost or repeated.
    boundary = [{"objectID": f"b{n}", "created_at_i": 1_999_002} for n in range(2)]
    first_window = hits(998, 2_000_000) + boundary
    tail = [{"objectID": f"t{n}", "created_at_i": 1_998_000} for n in range(2)]
    second_window = boundary + hits(996, 1_999_001, start=1000) + tail
    client, transport = offline(
        results(first_window, total=3000),
        results(second_window, total=2000),
        results(tail, total=2),
    )
    found = client.search(sort="date", since=1000).collect()
    ids = [hit["objectID"] for hit in found]
    assert len(ids) == len(set(ids)) == 998 + 998 + 2
    filters = [request.params.get("numericFilters") for request in transport.requests]
    assert filters == [
        "created_at_i>=1000",
        "created_at_i>=1000,created_at_i<=1999002",
        "created_at_i>=1000,created_at_i<=1998000",
    ]
    assert all("page" not in request.params for request in transport.requests)


def test_a_search_window_within_one_second_moves_on():
    one_second = [{"objectID": str(n), "created_at_i": 2_000_000} for n in range(1000)]
    client, transport = offline(
        results([{"objectID": "a", "created_at_i": 2_000_001}, *one_second[1:]], total=5000),
        results(one_second, total=4000),
        results([], total=0),
    )
    assert len(client.search(sort="date").collect()) == 1001
    assert transport.requests[2].params["numericFilters"] == "created_at_i<2000000"


def test_a_search_follows_its_pages_to_the_last():
    client, transport = offline(
        results(hits(2, 100), size=2, total=3),
        results(hits(1, 98, start=2), page=1, size=2, total=3),
        page_size=2,
    )
    assert len(client.search(sort="date").collect()) == 3
    assert [request.params.get("page") for request in transport.requests] == [None, "1"]


def test_a_bad_parameter():
    client, _ = offline(
        json_response(
            {"code": 400, "message": "Invalid syntax for numeric condition:created_at_i>abc"}, 400
        ),
        json_response(
            {"error": "orderBy must be defined when other query parameters are defined"}, 400
        ),
    )
    with pytest.raises(BadRequestError, match="Invalid syntax") as caught:
        client.search(numeric_filters="created_at_i>abc").collect()
    assert caught.value.status == 400
    with pytest.raises(BadRequestError, match="orderBy must be defined"):
        client.fetch("topstories", params={"limitToFirst": 3})


def test_missing_things():
    page = "<!doctype html>\n<html lang=en>\n<title>404 Not Found</title>\n<h1>Not Found</h1>"
    client, _ = offline(
        json_response(None),
        json_response({"error": "Permission denied"}, 401),
        json_response({"error": "Not Found", "status": 404}, 404),
        json_response(status=404, text=page),
    )
    with pytest.raises(NotFoundError, match="no such user"):
        client.user("nobody").collect()
    with pytest.raises(NotFoundError, match="Permission denied"):
        client.fetch("nosuch")
    with pytest.raises(NotFoundError, match="Not Found"):
        client.fetch("items/1")
    with pytest.raises(NotFoundError, match="404 Not Found") as caught:
        client.fetch("nosuch/1")
    assert "<" not in caught.value.message


def test_dead_and_deleted_items_are_kept():
    client, _ = offline(
        comment(8876, by="brett", dead=True, parent=8863, text=""),
        json_response({"id": 2, "deleted": True, "type": "comment", "time": 1}),
    )
    (dead, deleted) = client.items([8876, 2]).collect()
    assert dead["dead"] is True
    assert deleted == {"id": 2, "deleted": True, "type": "comment", "time": 1}


def test_comments_walk_the_thread_depth_first():
    answers = {
        "item/1.json": json_response({"id": 1, "type": "story", "time": 1, "kids": [2, 3, 9]}),
        "item/2.json": json_response(
            {"id": 2, "type": "comment", "time": 1, "deleted": True, "kids": [4]}
        ),
        "item/3.json": comment(3, dead=True),
        "item/4.json": comment(4, kids=[5]),
        "item/5.json": comment(5),
        "item/9.json": json_response(None),
    }
    client, transport = routed(answers)
    assert [c["id"] for c in client.item(1).comments()] == [2, 4, 5, 3]
    assert [c["id"] for c in client.item(1).comments(direct=True)] == [2, 3]

    client, transport = routed(answers)
    assert [c["id"] for c in client.item(1).comments(limit=2)] == [2, 4]
    assert paths(transport) == ["item/1.json", "item/2.json", "item/4.json"]


def test_resuming_comments_repeats_only_the_parent():
    answers = {
        "item/1.json": json_response({"id": 1, "type": "story", "time": 1, "kids": [2, 3]}),
        "item/2.json": comment(2, kids=[4]),
        "item/3.json": comment(3),
        "item/4.json": comment(4),
    }
    client, transport = routed(answers)
    query = client.item(1).comments()
    iterator = iter(query)
    assert next(iterator)["id"] == 2
    checkpoint = iterator.checkpoint
    assert checkpoint["child"] == {"inner": {"stack": [3, 4]}, "count": 1}
    before = len(transport.requests)
    assert [c["id"] for c in query.resume(checkpoint)] == [4, 3]
    assert paths(transport)[before:] == ["item/1.json", "item/4.json", "item/3.json"]


def test_comments_with_a_limit_of_zero_continue_when_the_limit_is_raised(tmp_path):
    answers = {
        "item/1.json": json_response({"id": 1, "type": "story", "time": 1, "kids": [2, 3]}),
        "item/2.json": comment(2, kids=[4]),
        "item/3.json": comment(3),
        "item/4.json": comment(4),
    }
    client, transport = routed(answers)
    progress = tmp_path / "item.json"

    def run(limit: int) -> list[int]:
        return [c["id"] for c in client.item(1).comments(limit=limit).resumable(progress)]

    assert run(0) == []
    assert paths(transport) == ["item/1.json"]
    assert run(2) == [2, 4]
    assert run(4) == [3]

    # A search result has to be asked for its replies, which a limit of zero
    # does not need.
    hit = {"objectID": "1", "created_at_i": 1}
    client, transport = routed(answers)
    progress = tmp_path / "hit.json"

    def walk(limit: int) -> list[int]:
        return [c["id"] for c in Query(client, Limited(_Walk(hit), limit)).resumable(progress)]

    assert walk(0) == []
    assert transport.requests == []
    assert walk(2) == [2, 4]
    assert paths(transport) == ["item/1.json", "item/2.json", "item/4.json"]


def test_comments_stopped_by_their_limit_continue_when_the_limit_is_raised(tmp_path):
    # comments() follows an item step, and an item already finished is not
    # visited again, so the comments step runs here on its own.
    story = {"id": 1, "type": "story", "time": 1, "kids": [2, 5]}
    client, transport = routed(
        {
            "item/2.json": comment(2, kids=[3, 4]),
            "item/3.json": comment(3),
            "item/4.json": comment(4),
            "item/5.json": comment(5, kids=[6]),
            "item/6.json": comment(6),
        }
    )
    progress = tmp_path / "comments.json"

    def run(limit: int) -> list[int]:
        return [c["id"] for c in Query(client, Limited(_Walk(story), limit)).resumable(progress)]

    assert run(2) == [2, 3]
    assert run(4) == [4, 5]
    assert paths(transport) == ["item/2.json", "item/3.json", "item/4.json", "item/5.json"]
    transport.requests.clear()
    assert run(4) == []
    assert transport.requests == []


def test_a_checkpoint_of_another_query_is_refused():
    page = {"request": {"method": "GET", "url": "item/2.json"}}
    other = {"parent": None, "child": {"inner": page, "count": 0}}
    client, _ = routed({"item/1.json": json_response({"id": 1, "type": "story", "time": 1})})
    with pytest.raises(ConfigurationError, match="a comments step cannot continue"):
        client.item(1).comments().resume(other).collect()
    client, _ = offline()
    with pytest.raises(ConfigurationError, match="a paged step cannot continue"):
        client.search("x", sort="date").resume({"inner": {"skip": 3}, "count": 3}).collect()


def test_a_query_string_in_a_path_goes_to_the_right_api_and_stays():
    sent: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={"id": 8863, "hits": []})

    transport = HttpxTransport(httpx.Client(transport=httpx.MockTransport(handle)))
    client = HackerNews(transport=transport, search_interval=0)
    instant(client)
    client.fetch("item/8863?print=pretty")
    client.fetch("search?query=rust&tags=story", params={"page": 2})
    assert sent == [
        f"{FIREBASE}/item/8863.json?print=pretty",
        f"{SEARCH}/search?query=rust&tags=story&page=2",
    ]


def test_comments_of_search_results_start_from_the_official_api():
    client, transport = routed(
        {
            "search": json_response({"hits": [{"objectID": "1", "created_at_i": 5}]}),
            "item/1.json": json_response({"id": 1, "type": "story", "time": 1, "kids": [2]}),
            "item/2.json": comment(2),
        }
    )
    assert [c["id"] for c in client.search("x").comments()] == [2]
    assert paths(transport) == ["search", "item/1.json", "item/2.json"]


def test_conversation_flattens_the_tree_and_skips_what_search_lacks():
    tree = {
        "id": 2,
        "children": [
            {"id": 3, "parent_id": 2, "children": [{"id": 5, "parent_id": 3, "children": []}]},
            {"id": 4, "parent_id": 2, "children": []},
        ],
    }
    client, transport = routed(
        {
            "item/1.json": json_response({"id": 1, "type": "story", "time": 1, "dead": True}),
            "item/2.json": json_response({"id": 2, "type": "story", "time": 1}),
            "items/1": json_response({"error": "Not Found", "status": 404}, 404),
            "items/2": json_response(tree),
        }
    )
    thread = client.items([1, 2]).conversation().collect()
    assert [(c["id"], c["children"]) for c in thread] == [(3, [5]), (5, []), (4, [])]
    assert paths(transport) == ["item/1.json", "items/1", "item/2.json", "items/2"]


def test_lists_leave_out_missing_items_and_stop_at_the_limit():
    client, transport = routed(
        {
            "topstories.json": json_response([1, 2, 3, 4]),
            "item/1.json": json_response({"id": 1, "type": "story", "time": 1}),
            "item/2.json": json_response(None),
            "item/3.json": json_response({"id": 3, "type": "job", "time": 1}),
        }
    )
    assert [item["id"] for item in client.top(limit=2)] == [1, 3]
    assert paths(transport) == ["topstories.json", "item/1.json", "item/2.json", "item/3.json"]


@pytest.mark.parametrize("name", ["new", "best", "ask", "show", "jobs"])
def test_each_list_of_stories_has_a_path_of_its_own(name):
    path = "jobstories.json" if name == "jobs" else f"{name}stories.json"
    story = {"id": 7, "type": "story", "title": "A made-up story", "time": 1}
    client, transport = routed({path: json_response([7, 8]), "item/7.json": json_response(story)})
    assert getattr(client, name)(limit=1).collect() == [story]
    assert paths(transport) == [path, "item/7.json"]


def test_authors_are_looked_up_once_each():
    client, transport = routed(
        {
            "item/1.json": comment(1, by="ann"),
            "item/2.json": comment(2, by="ann"),
            "item/3.json": json_response({"id": 3, "deleted": True, "type": "comment", "time": 1}),
            "item/4.json": comment(4, by="bo"),
            "user/ann.json": json_response({"id": "ann", "created": 1, "karma": 5}),
            "user/bo.json": json_response(None),
        }
    )
    assert [user["id"] for user in client.items([1, 2, 3, 4]).authors()] == ["ann"]
    assert paths(transport)[4:] == ["user/ann.json", "user/bo.json"]


def test_throttled_searches_wait():
    throttled = json_response({"message": "Too many requests", "status": 429}, 429)
    client, _ = offline(throttled, json_response({"hits": [{"objectID": "1"}]}))
    assert client.search("x").collect() == [{"objectID": "1"}]
    assert client._sleep.__self__.sleeps == [60.0]

    told = json_response({"message": "Too many requests"}, 429, {"Retry-After": "7"})
    client, _ = offline(told, json_response({"hits": []}))
    client.search("x").collect()
    assert client._sleep.__self__.sleeps == [7.0]


def test_searches_are_spaced_out_and_the_official_api_is_not():
    client, _ = offline(
        json_response({"hits": []}),
        comment(1),
        comment(2),
        json_response({"hits": []}),
        search_interval=SEARCH_INTERVAL,
    )
    client.search("a").collect()
    client.items([1, 2]).collect()
    client.search("b").collect()
    assert client._sleep.__self__.sleeps == [pytest.approx(SEARCH_INTERVAL)]


def test_searches_running_together_on_one_client_are_spaced_out():
    class Awaiting(MockTransport):
        async def asend(self, request):
            await asyncio.sleep(0)
            return self._answer(request)

    answer = json_response({"hits": [{"objectID": "1"}]})
    transport = Awaiting(lambda request: answer)
    client = HackerNews(transport=transport, search_interval=SEARCH_INTERVAL)
    clock = instant(client)

    async def both():
        await asyncio.gather(client.search("a").acollect(), client.search("b").acollect())

    asyncio.run(both())
    assert clock.sleeps == [pytest.approx(SEARCH_INTERVAL)]
    assert client.stats.remaining is None

    client.search_interval = 2.0
    assert client.search_interval == 2.0
    clock.now += 60
    asyncio.run(both())
    assert clock.sleeps[1:] == [pytest.approx(2.0)]


def test_a_search_by_date_gives_each_hit_once_across_the_cap_with_small_pages():
    # Items 998 to 1001 share one second, so the cap falls inside it, and with
    # one hit per page the hits of that second before the cap are on pages of
    # their own.
    items = [{"objectID": str(n), "created_at_i": 2_000_000 - n} for n in range(998)]
    items += [{"objectID": str(n), "created_at_i": 2_000_000 - 998} for n in range(998, 1002)]
    items += [{"objectID": str(n), "created_at_i": 2_000_000 - n} for n in range(1002, 1500)]

    def answer(request: Request):
        size = int(request.params["hitsPerPage"])
        page = int(request.params.get("page", 0))
        found = items
        for condition in str(request.params.get("numericFilters", "")).split(","):
            if condition.startswith("created_at_i<="):
                found = [i for i in found if i["created_at_i"] <= int(condition[14:])]
            elif condition.startswith("created_at_i<"):
                found = [i for i in found if i["created_at_i"] < int(condition[13:])]
        capped = found[:1000]
        return results(
            capped[page * size : (page + 1) * size], page=page, size=size, total=len(found)
        )

    everything = [str(n) for n in range(1500)]
    for page_size in (1, 2, 3, 1000):
        client = HackerNews(transport=MockTransport(answer), page_size=page_size)
        instant(client)
        ids = [hit["objectID"] for hit in client.search(sort="date")]
        assert ids == everything, page_size
        query = client.paginate("search_by_date", params={"hitsPerPage": page_size})
        assert [hit["objectID"] for hit in query] == everything, page_size

    # Resuming at the cap, or just after it, keeps what was given.
    client = HackerNews(transport=MockTransport(answer), page_size=1)
    instant(client)
    query = client.search(sort="date")
    for count in (999, 1000):
        iterator = iter(query)
        taken = [next(iterator)["objectID"] for _ in range(count)]
        rest = [hit["objectID"] for hit in query.resume(iterator.checkpoint)]
        assert taken + rest == everything, count


def test_a_search_by_date_stopped_by_its_limit_continues_when_the_limit_is_raised(tmp_path):
    found = hits(20, 2_000_000)

    def answer(request: Request):
        size = int(request.params["hitsPerPage"])
        page = int(request.params.get("page", 0))
        return results(
            found[page * size : (page + 1) * size], page=page, size=size, total=len(found)
        )

    transport = MockTransport(answer)
    client = HackerNews(transport=transport, search_interval=0)
    instant(client)
    progress = tmp_path / "search.json"

    def run(limit: int) -> list[str]:
        query = client.search("rust", sort="date", limit=limit, api_key="a-made-up-key")
        return [hit["objectID"] for hit in query.resumable(progress)]

    assert run(4) == ["0", "1", "2", "3"]
    assert "a-made-up-key" not in progress.read_text()
    transport.requests.clear()
    assert run(8) == ["4", "5", "6", "7"]
    (sent,) = transport.requests
    assert sent.params["page"] == "1"
    assert sent.params["api_key"] == "a-made-up-key"
    transport.requests.clear()
    assert run(8) == []
    assert transport.requests == []


def test_query_types():
    client = HackerNews()
    assert isinstance(client.top(), Items)
    assert isinstance(client.item(1).comments(), Items)
    assert isinstance(client.item(1).conversation(), Items)
    assert isinstance(client.search("x"), Items)
    assert isinstance(client.search("x").authors(), Users)
    assert isinstance(client.user("x").submissions(), Items)
