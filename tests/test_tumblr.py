"""Tumblr.

The first half replays recordings of the real API (``pytest --record -k tumblr``
makes them again). Before a recording is saved, ``ANONYMISE`` replaces the
blogs other than Tumblr's own, with what they wrote, and cuts each page of
notes to three, since that endpoint has no page size. The likes cassette is
written by hand, as its ``note`` says, because no blog of Tumblr's own shares
its likes. The second half uses hand-written responses, with error bodies
copied from the real API, for what cannot be recorded on demand.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from urllib.parse import urlsplit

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
)
from socialreaper.platforms.tumblr import Blogs, Posts, Tumblr
from socialreaper.testing import (
    FakeClock,
    MockTransport,
    instant,
    json_response,
)

from .anonymiser import Anonymiser, Rule

STAFF_UUID = "t:0aY0xL2Fi1OFJg4YxpmegQ"
CHANGES_UUID = "t:WX5xItRbCiJH_GJDsIdhAQ"
#: A post on the staff blog with thousands of notes.
STAFF_POST = "818408523445731328"
#: The staff blog's second post, from 15 May 2008.
OLD_STAFF_POST = "34932516"
#: Tumblr's own blogs, by name and by uuid.
OFFICIAL = ("staff", "changes", "engineering")
OFFICIAL_UUIDS = (STAFF_UUID, CHANGES_UUID, "t:CwoihvyyOxn8Mk5TUS0KDg")

AVATARS = [f"avatar_url.{size}" for size in (16, 24, 30, 40, 48, 64, 96, 128, 512)]
#: What a post's author wrote, in the block format and the legacy one.
WORDS = [
    "summary",
    "title",
    "body",
    "caption",
    "question",
    "answer",
    "description",
    "reblog.comment",
    "reblog.tree_html",
    "content.text",
    "content.title",
    "content.description",
    "content.alt_text",
    "content.caption",
    "photos.caption",
]
#: Pictures and videos, which stay on Tumblr's own media hosts.
MEDIA = [
    "short_url",
    "content.media.url",
    "content.media.poster.url",
    "content.poster.url",
    "photos.original_size.url",
    "photos.alt_sizes.url",
    "video_url",
    "thumbnail_url",
    "audio_url",
]
#: Links that leave Tumblr, where a stand-in on the same host would still
#: name the blog or its owner's website, and legacy fields about other blogs.
LINKS = [
    "slug",
    "parent_post_url",
    "source_url",
    "source_title",
    "link_url",
    "image_permalink",
    "content.formatting",
    "content.url",
    "content.display_url",
    "content.site_name",
    "content.author",
    "content.embed_html",
    "content.embed_url",
    "content.embed_iframe",
    "content.attribution",
    "reblogged_from_name",
    "reblogged_from_title",
    "reblogged_from_url",
    "reblogged_from_uuid",
    "reblogged_root_name",
    "reblogged_root_title",
    "reblogged_root_url",
    "reblogged_root_uuid",
]


def _note(item) -> bool:
    return "blog_uuid" in item and "timestamp" in item


def _reblogs_a_stranger(item) -> bool:
    """A note for a reblog whose parent is not one of Tumblr's own blogs."""
    return _note(item) and item.get("reblog_parent_blog_name") not in (None, *OFFICIAL)


def _shares_a_stranger(item) -> bool:
    """A post of Tumblr's own that reblogs or quotes someone else's blog."""
    if item.get("blog_name") not in OFFICIAL or "id_string" not in item:
        return False
    trail = [entry.get("blog", {}).get("name") for entry in item.get("trail", [])]
    links = [
        mark.get("url") or ""
        for block in item.get("content", [])
        for mark in block.get("formatting", [])
    ]
    blogs = [urlsplit(link).hostname or "" for link in links]
    quoted = [host.removesuffix(".tumblr.com") for host in blogs if host.endswith(".tumblr.com")]
    others = set(trail + quoted) - {*OFFICIAL, "www", "help"}
    return bool(others)


ANONYMISE = Anonymiser(
    # A page of notes. The endpoint has no page size, so it is cut down.
    Rule(lambda item: "notes" in item and "total_notes" in item, trim={"notes": 3}),
    Rule(
        _reblogs_a_stranger,
        ids=["blog_uuid", "post_id", "reblog_parent_post_id"],
        handles=["blog_name", "reblog_parent_blog_name"],
        text=["reply_text", "added_text"],
        urls=AVATARS,
        clear=["blog_url", "reblog_parent_blog_url", "formatting"],
    ),
    # A like, reply or reblog of a post.
    Rule(
        _note,
        ids=["blog_uuid", "post_id"],
        handles=["blog_name"],
        text=["reply_text", "added_text"],
        urls=AVATARS,
        clear=["blog_url", "formatting"],
    ),
    # A blog. A post's trail has one without a uuid in the legacy format.
    Rule(
        lambda item: "name" in item and ("uuid" in item or "can_be_followed" in item),
        ids=["uuid"],
        handles=["name"],
        names=["title"],
        text=["description", "ask_page_title"],
        urls=[
            "avatar.url",
            "theme.header_image",
            "theme.header_image_focused",
            "theme.header_image_scaled",
            "theme.header_image_poster",
        ],
        clear=["url"],
    ),
    # An entry in a post's trail: the post it reblogs, or one further up.
    Rule(
        lambda item: "post" in item and "blog" in item and "content" in item,
        owner="blog",
        ids=["post.id"],
        text=["content", "content_raw", *WORDS],
        urls=MEDIA,
        clear=LINKS,
    ),
    Rule(_shares_a_stranger, text=WORDS, urls=["post_url", *MEDIA], clear=LINKS),
    # A post.
    Rule(
        lambda item: "blog_name" in item and "id_string" in item,
        owner="blog",
        ids=["id", "id_string"],
        handles=["blog_name"],
        text=WORDS,
        urls=MEDIA,
        clear=["post_url", "tags", *LINKS],
    ),
    keep=[*OFFICIAL, *OFFICIAL_UUIDS],
)


@pytest.fixture
def tumblr(make_client) -> Tumblr:
    return make_client(Tumblr, anonymise=ANONYMISE, api_key="test-api-key")


def recorded_paths(client: Tumblr) -> list[str]:
    """The paths of the requests a replayed test could draw on, below ``/v2/``."""
    cassette = client._transport.cassette
    return [i["request"]["url"].split("/v2/", 1)[1] for i in cassette.interactions]


def test_blog(tumblr, first):
    blog = first(tumblr.blog("staff"))
    assert blog["name"] == "staff"
    assert blog["uuid"] == STAFF_UUID
    assert {"title", "posts", "updated", "url", "avatar", "share_likes"} <= blog.keys()


def test_blog_by_hostname_and_by_uuid(tumblr, first):
    assert first(tumblr.blog("engineering.tumblr.com"))["name"] == "engineering"
    fields = ["name", "title", "uuid", "share_likes"]
    blog = first(tumblr.blog(CHANGES_UUID, fields=fields))
    assert blog["name"] == "changes"
    assert sorted(blog) == sorted(fields)


def test_missing_blog(tumblr, first):
    with pytest.raises(NotFoundError, match="Not Found") as caught:
        first(tumblr.blog("socialreaper-no-such-blog-x9"))
    assert caught.value.status == 404


def test_blog_posts_follow_pages(tumblr, collect, mode):
    tumblr.page_size = 1
    posts = collect(tumblr.blog("changes").posts(limit=2))
    assert len(posts) == 2
    assert len({post["id_string"] for post in posts}) == 2
    assert all(post["blog_name"] == "changes" and post["type"] == "blocks" for post in posts)
    assert {"content", "layout", "trail", "original_type", "timestamp", "tags"} <= posts[0].keys()
    assert posts[0]["timestamp"] > posts[1]["timestamp"]
    if mode == "sync" and hasattr(tumblr._transport, "cassette"):
        # The blog is named, so nothing looks it up first.
        assert recorded_paths(tumblr) == ["blog/changes/posts"] * 2


def test_posts_of_one_type_oldest_first(tumblr, collect):
    tumblr.page_size = 2
    posts = collect(tumblr.blog("staff").posts(type="photo", order="asc", limit=3))
    assert len(posts) == 3
    assert len({post["id_string"] for post in posts}) == 3
    assert all(post["original_type"] == "photo" for post in posts)
    stamps = [post["timestamp"] for post in posts]
    assert stamps == sorted(stamps)
    assert any(block["type"] == "image" for block in posts[0]["content"])


def test_posts_with_all_of_several_tags(tumblr, collect):
    tags = ["features", "community"]
    tumblr.page_size = 1
    posts = collect(tumblr.blog("staff").posts(tag=tags, order="asc", limit=2))
    assert 0 < len(posts) <= 2
    assert len({post["id_string"] for post in posts}) == len(posts)
    assert all(set(tags) <= set(post["tags"]) for post in posts)


def test_posts_in_the_legacy_format_as_plain_text(tumblr, collect):
    posts = collect(tumblr.blog("staff").posts(npf=False, filter="text", order="asc", limit=2))
    assert len(posts) == 2
    assert all(post["type"] != "blocks" and "content" not in post for post in posts)
    texts = [post.get("body") or post.get("caption") or "" for post in posts]
    assert all(text and "<p>" not in text for text in texts)


def test_posts_in_a_time_range(tumblr, collect):
    # The staff blog posted on 8, 15 and 16 May 2008, and only once in between.
    posts = collect(
        tumblr.blog("staff").posts(
            since="2008-05-10", until=datetime(2008, 5, 16, tzinfo=UTC), order="asc", limit=2
        )
    )
    assert [post["id_string"] for post in posts] == [OLD_STAFF_POST]


def test_post(tumblr, first):
    post = first(tumblr.post("staff", OLD_STAFF_POST))
    assert post["id_string"] == OLD_STAFF_POST
    assert post["blog_name"] == "staff"
    assert post["type"] == "blocks"
    assert post["date"].startswith("2008-05-15")


def test_missing_post(tumblr, first):
    with pytest.raises(NotFoundError):
        first(tumblr.post("staff", 1))


def test_post_notes(tumblr, collect, mode):
    post = tumblr.post("staff", STAFF_POST)
    notes = collect(post.notes(limit=3))
    assert len(notes) == 3
    assert all(note["type"] in {"like", "reblog", "reply", "posted"} for note in notes)
    assert all({"timestamp", "blog_name"} <= note.keys() for note in notes)
    talk = collect(post.notes(mode="conversation", limit=2))
    assert len(talk) == 2
    assert all(note["type"] in {"reply", "reblog"} for note in talk)
    if mode == "sync" and hasattr(tumblr._transport, "cassette"):
        # The post is named, so nothing looks it up first.
        assert recorded_paths(tumblr) == ["blog/staff/notes"] * 2


def test_posts_chain_to_their_notes(tumblr, collect):
    posts = tumblr.blog("staff").posts(order="asc", limit=2)
    # A reblog has a post_id of its own.
    notes = collect(posts.notes(limit=2).with_parent("parent_post_id"))
    assert len(notes) == 4
    assert len({note["parent_post_id"] for note in notes}) == 2
    assert all("type" in note and "timestamp" in note for note in notes)


def test_tagged(tumblr, collect):
    tumblr.page_size = 1
    posts = collect(tumblr.tagged("gif", limit=2))
    assert len(posts) == 2
    assert len({post["id_string"] for post in posts}) == 2
    assert all(post["type"] == "blocks" for post in posts)
    # A featured tag: each page starts before the time the last post was featured.
    featured = [post["featured_timestamp"] for post in posts]
    assert featured == sorted(featured, reverse=True)


def test_likes(tumblr, collect):
    tumblr.page_size = 2
    posts = collect(tumblr.blog("socialreaper-example").likes(limit=3))
    assert len(posts) == 3
    assert all("liked_timestamp" in post for post in posts)
    liked = [post["liked_timestamp"] for post in posts]
    assert liked == sorted(liked, reverse=True)


def test_likes_that_a_blog_does_not_share(tumblr, first):
    with pytest.raises(ForbiddenError, match="Not authorized") as caught:
        first(tumblr.blog("staff").likes(limit=2))
    assert caught.value.status == 403


def test_generic_calls(tumblr, fetch, collect):
    body = fetch(tumblr, "stats")
    assert body["meta"]["status"] == 200
    assert "tumblelog_count" in body["response"]
    params = {"limit": 2, "npf": True, "sort": "asc"}
    posts = collect(tumblr.paginate("blog/staff/posts", params=params, limit=3))
    assert len(posts) == 3
    assert all(post["blog_name"] == "staff" for post in posts)


def test_resume_part_way_through(tumblr):
    tumblr.page_size = 1
    query = tumblr.blog("staff").posts(order="asc", limit=2)
    everything = [post["id_string"] for post in query]
    iterator = iter(query)
    taken = [next(iterator)["id_string"]]
    rest = [post["id_string"] for post in query.resume(iterator.checkpoint)]
    assert taken + rest == everything
    assert len(everything) == 2


# -- hand-written responses ----------------------------------------------------


def ok(response, headers=None):
    return json_response({"meta": {"status": 200, "msg": "OK"}, "response": response}, 200, headers)


def failure(status, msg, errors=None, response=(), headers=None):
    body = {"meta": {"status": status, "msg": msg}, "response": response}
    if errors is not None:
        body["errors"] = errors
    return json_response(body, status, headers)


def allowance(hour=(999, 3600), day=(4999, 86400)) -> dict[str, str]:
    """Rate-limit headers as Tumblr sends them: requests left and seconds to the reset."""
    return {
        "X-Ratelimit-Perhour-Limit": "1000",
        "X-Ratelimit-Perhour-Remaining": str(hour[0]),
        "X-Ratelimit-Perhour-Reset": str(hour[1]),
        "X-Ratelimit-Perday-Limit": "5000",
        "X-Ratelimit-Perday-Remaining": str(day[0]),
        "X-Ratelimit-Perday-Reset": str(day[1]),
    }


def next_link(path, **params):
    return {"next": {"href": f"/v2/{path}", "method": "GET", "query_params": params}}


def offline(*responses, **options) -> tuple[Tumblr, MockTransport, FakeClock]:
    transport = MockTransport(list(responses))
    client = Tumblr("the-api-key", transport=transport, **options)
    return client, transport, instant(client)


# What the API calls a throttled response. The detail is a random phrase.
LIMIT_EXCEEDED = {
    "title": "Limit Exceeded",
    "code": 0,
    "detail": "Errorino miserabile. Prova ancora.",
}


def test_the_key_is_a_query_parameter_and_stays_out_of_requests():
    client, transport, _ = offline(ok({"blog": {"name": "staff"}}))
    query = client.blog("staff")
    assert query.collect() == [{"name": "staff"}]
    (sent,) = transport.requests
    assert sent.url == "https://api.tumblr.com/v2/blog/staff/info"
    assert sent.params == {"api_key": "the-api-key"}
    assert sent.headers["User-Agent"].startswith("socialreaper/")
    assert "api_key" not in query._node.node.request.params


def test_a_bad_key():
    # Tumblr answers a bad key with a joke and no rate-limit headers.
    errors = [{"title": "Unauthorized", "code": 0, "detail": "Tumblr went thud. Try again."}]
    client, _, _ = offline(failure(401, "Unauthorized", errors))
    with pytest.raises(AuthenticationError, match="Unauthorized") as caught:
        client.blog("staff").collect()
    assert "the-api-key" not in str(caught.value)
    assert "thud" not in str(caught.value)
    assert caught.value.code is None


def test_a_missing_blog():
    errors = [{"title": "Not Found", "code": 0, "detail": "Something goofed. Try again."}]
    client, _, _ = offline(failure(404, "Not Found", errors, headers=allowance()))
    with pytest.raises(NotFoundError, match="Not Found") as caught:
        client.blog("no-such-blog").posts().collect()
    assert caught.value.request.url == "blog/no-such-blog/posts"


def test_a_bad_parameter():
    errors = [{"title": "Bad Request", "code": 5016, "detail": "invalid parameter 'bogus'"}]
    client, _, _ = offline(failure(400, "Bad Request", errors, headers=allowance()))
    with pytest.raises(BadRequestError, match="Bad Request: invalid parameter 'bogus'") as caught:
        client.blog("staff").posts(type="bogus").collect()
    assert caught.value.code == 5016
    assert caught.value.status == 400


def test_several_errors_in_one_response():
    errors = [
        {"title": "Bad Request", "code": 3002, "detail": "Unknown attribute 'nope' requested"},
        {"title": "Bad Request", "code": 3005, "detail": "The attribute 'likes' must be optional"},
    ]
    client, _, _ = offline(failure(400, "Bad Request", errors, headers=allowance()))
    with pytest.raises(BadRequestError, match=r"Unknown attribute.*; The attribute") as caught:
        client.blog("staff", fields=["nope", "likes"]).collect()
    assert caught.value.code == 3002


def test_an_endpoint_that_needs_oauth_is_forbidden_not_a_bad_key():
    logged_out = [
        {"title": "Unauthorized", "code": 1034, "detail": "You must be logged in to use this."}
    ]
    client, _, _ = offline(failure(401, "Unauthorized", logged_out, headers=allowance()))
    with pytest.raises(ForbiddenError, match="You must be logged in") as caught:
        client.fetch(f"blog/staff/posts/{STAFF_POST}")
    assert caught.value.code == 1034

    # Followers, the queue and drafts give no code. The allowance headers show the key was accepted.
    joke = [{"title": "Unauthorized", "code": 0, "detail": "Hit a glitch. Try again."}]
    client, _, _ = offline(failure(401, "Unauthorized", joke, headers=allowance()))
    with pytest.raises(ForbiddenError, match="needs a user's OAuth token"):
        client.fetch("blog/staff/followers")


def test_data_a_blog_does_not_share_is_forbidden():
    client, _, _ = offline(failure(403, "Forbidden", response="Not authorized."))
    with pytest.raises(ForbiddenError, match="Forbidden: Not authorized"):
        client.blog("staff").likes().collect()
    client, _, _ = offline(failure(403, "Forbidden", response={}))
    with pytest.raises(ForbiddenError, match="Forbidden"):
        client.fetch("blog/staff/following")


def test_throttling_waits_for_the_hourly_window():
    throttled = failure(
        429, "Limit Exceeded", [LIMIT_EXCEEDED], headers=allowance(hour=(0, 12), day=(4000, 5000))
    )
    client, transport, clock = offline(throttled, ok({"blog": {"name": "staff"}}))
    assert client.blog("staff").collect() == [{"name": "staff"}]
    assert clock.sleeps == [12.0]
    assert len(transport.requests) == 2


def test_throttling_without_a_spent_window_waits_a_minute():
    # Limits per address and per endpoint have no headers of their own.
    throttled = failure(429, "Limit Exceeded", [LIMIT_EXCEEDED], headers=allowance())
    bare = failure(429, "Limit Exceeded", [LIMIT_EXCEEDED])
    client, _, clock = offline(throttled, bare, ok({"blog": {"name": "staff"}}))
    assert client.blog("staff").collect() == [{"name": "staff"}]
    assert clock.sleeps == [60.0, 60.0]


def test_throttling_that_says_to_go_on_at_once_backs_off():
    throttled = failure(429, "Limit Exceeded", [LIMIT_EXCEEDED], headers={"Retry-After": "0"})
    client, _, clock = offline(throttled, throttled, ok({"blog": {"name": "staff"}}))
    assert client.blog("staff").collect() == [{"name": "staff"}]
    assert clock.sleeps == [1.0, 10.0]


def test_an_empty_hourly_window_delays_the_next_request():
    client, _, clock = offline(
        ok({"blog": {"name": "a"}}, allowance(hour=(0, 30))), ok({"blog": {"name": "b"}})
    )
    client.blog("a").collect()
    client.blog("b").collect()
    assert clock.sleeps == [30.0]


def test_an_hourly_wait_longer_than_max_wait_is_raised():
    throttled = failure(429, "Limit Exceeded", [LIMIT_EXCEEDED], headers=allowance(hour=(0, 1200)))
    client, transport, clock = offline(throttled, max_wait=600)
    with pytest.raises(RateLimitError, match="Limit Exceeded") as caught:
        client.blog("staff").collect()
    assert not isinstance(caught.value, QuotaExceededError)
    assert caught.value.retry_after == 1200
    assert clock.sleeps == []
    assert len(transport.requests) == 1


def test_a_spent_daily_quota_is_raised_and_nothing_more_is_sent():
    spent = allowance(hour=(0, 900), day=(0, 40000))
    throttled = failure(429, "Limit Exceeded", [LIMIT_EXCEEDED], headers=spent)
    client, transport, clock = offline(throttled, ok({"blog": {"name": "staff"}}), max_wait=None)
    with pytest.raises(QuotaExceededError, match="Limit Exceeded") as caught:
        client.blog("staff").collect()
    assert caught.value.retry_after == 40000
    with pytest.raises(QuotaExceededError, match="daily request quota") as caught:
        client.blog("staff").collect()
    assert caught.value.retry_after == 40000
    assert caught.value.request.url == "blog/staff/info"
    assert len(transport.requests) == 1
    assert clock.sleeps == []
    # A day later the quota is back.
    clock.now += 40001
    assert client.blog("staff").collect() == [{"name": "staff"}]


def test_the_last_request_of_the_day_succeeds_and_the_next_is_refused():
    client, transport, clock = offline(ok({"blog": {"name": "a"}}, allowance(day=(0, 5000))))
    assert client.blog("a").collect() == [{"name": "a"}]
    with pytest.raises(QuotaExceededError) as caught:
        client.blog("b").collect()
    assert caught.value.retry_after == 5000
    assert len(transport.requests) == 1
    assert clock.sleeps == []


def test_next_links_are_followed_and_a_key_in_one_is_dropped():
    link = next_link(
        "blog/staff/posts?limit=1&npf=true&tumblelog=staff&page_number=abc&api_key=leaked",
        limit="1",
        npf="true",
        tumblelog="staff",
        page_number="abc",
        api_key="leaked",
    )
    client, transport, _ = offline(
        ok({"posts": [{"id_string": "1"}], "total_posts": 2, "_links": link}),
        # The last page has no links at all.
        ok({"posts": [{"id_string": "2"}], "total_posts": 2}),
        page_size=1,
    )
    iterator = iter(client.blog("staff").posts())
    assert next(iterator) == {"id_string": "1"}
    checkpoint = json.dumps(iterator.checkpoint)
    assert "page_number" in checkpoint
    assert "leaked" not in checkpoint
    assert "the-api-key" not in checkpoint
    assert [post["id_string"] for post in iterator] == ["2"]
    assert transport.requests[1].url == "https://api.tumblr.com/v2/blog/staff/posts"
    assert transport.requests[1].params == {
        "limit": "1",
        "npf": "true",
        "tumblelog": "staff",
        "page_number": "abc",
        "api_key": "the-api-key",
    }
    assert len(transport.requests) == 2


def test_a_next_link_that_names_only_its_cursor_keeps_the_format_and_filters_asked_for():
    # Tumblr's documentation shows links that carry nothing but the cursor.
    link = next_link("blog/staff/posts", page_number="n2")
    client, transport, _ = offline(ok({"posts": [{"id": 1}], "_links": link}), ok({"posts": []}))
    client.blog("staff").posts(
        tag=["a", "b"], npf=False, filter="text", notes_info=True, reblog_info=True
    ).collect()
    first, second = transport.requests
    assert second.params == {**first.params, "page_number": "n2"}


def test_a_next_link_replaces_the_place_the_request_started_from():
    # Tumblr refuses offset together with before or after.
    link = next_link("blog/staff/likes", before="1700000000")
    client, transport, _ = offline(
        ok({"liked_posts": [{"id": 1}], "_links": link}), ok({"liked_posts": []})
    )
    client.blog("staff").likes(since=1600000000, offset=0).collect()
    assert transport.requests[1].params == {
        "limit": "20",
        "npf": "true",
        "before": "1700000000",
        "api_key": "the-api-key",
    }


def test_oldest_first_lists_are_paged_by_time_not_by_their_link():
    # Following the link of a list sorted oldest first gives an empty page.
    link = next_link("blog/staff/posts", limit="2", sort="asc", tumblelog="staff", page_number="x")
    client, transport, _ = offline(
        ok({"posts": [{"id": 1, "timestamp": 100}, {"id": 2, "timestamp": 200}], "_links": link}),
        ok({"posts": [{"id": 3, "timestamp": 300}, {"id": 4, "timestamp": 400}], "_links": link}),
        # The link is still how the API says whether there is more.
        ok({"posts": [{"id": 5, "timestamp": 500}]}),
        page_size=2,
    )
    posts = client.blog("staff").posts(order="asc", until=900, offset=0).collect()
    assert [post["id"] for post in posts] == [1, 2, 3, 4, 5]
    assert transport.requests[1].params == {
        "limit": "2",
        "npf": "true",
        "sort": "asc",
        "before": "900",
        "after": "200",
        "api_key": "the-api-key",
    }
    assert transport.requests[2].params["after"] == "400"
    assert len(transport.requests) == 3


def test_a_next_link_with_only_an_href():
    link = {"next": {"href": "/v2/blog/staff/pages?limit=1&offset=1", "method": "GET"}}
    client, transport, _ = offline(
        ok({"pages": [{"path": "/a"}], "total_pages": 2, "_links": link}),
        ok({"pages": [{"path": "/b"}], "total_pages": 2}),
    )
    pages = client.paginate("blog/staff/pages", params={"limit": 1}).collect()
    assert [page["path"] for page in pages] == ["/a", "/b"]
    assert transport.requests[1].params == {"limit": "1", "offset": "1", "api_key": "the-api-key"}


def test_a_link_on_an_empty_page_is_not_followed():
    link = next_link("blog/staff/notes", id="5", mode="all", before_timestamp="100")
    client, transport, _ = offline(ok({"notes": [], "total_notes": 0, "_links": link}))
    assert client.post("staff", 5).notes().collect() == []
    assert len(transport.requests) == 1


def test_several_tags_are_spelled_the_way_tumblr_reads_lists():
    link = next_link("blog/staff/posts", limit="20", npf="true", tag=["a", "b c"], page_number="n2")
    client, transport, _ = offline(ok({"posts": [{"id": 1}], "_links": link}), ok({"posts": []}))
    client.blog("staff").posts(tag=["a", "b c"]).collect()
    first, second = transport.requests
    assert first.params == {
        "limit": "20",
        "npf": "true",
        "tag[0]": "a",
        "tag[1]": "b c",
        "api_key": "the-api-key",
    }
    assert second.params == {**first.params, "page_number": "n2"}
    # One tag needs no index.
    client, transport, _ = offline(ok({"posts": []}))
    client.blog("staff").posts(tag="a").collect()
    assert transport.requests[0].params["tag"] == "a"


def test_page_sizes_follow_the_limit():
    def asked(build, page_size: int | None = None) -> str:
        client, transport, _ = offline(ok({"posts": []}), ok([]), page_size=page_size)
        build(client).collect()
        return transport.requests[0].params["limit"]

    assert asked(lambda client: client.blog("staff").posts()) == "20"
    assert asked(lambda client: client.blog("staff").posts(limit=3)) == "3"
    assert asked(lambda client: client.blog("staff").posts(limit=500)) == "20"
    assert asked(lambda client: client.blog("staff").posts(limit=500), page_size=5) == "5"
    assert asked(lambda client: client.blog("staff").likes(limit=7)) == "7"
    assert asked(lambda client: client.blog("staff").likes(), page_size=7) == "7"
    assert asked(lambda client: client.tagged("gif", limit=1)) == "1"
    assert asked(lambda client: client.tagged("gif"), page_size=5) == "5"
    assert asked(lambda client: client.tagged("gif"), page_size=50) == "20"


def test_format_options():
    client, transport, _ = offline(*[ok({"posts": [{"id": 1}]}) for _ in range(4)])
    client.blog("staff").posts().collect()
    client.blog("staff").posts(npf=False, filter="raw", notes_info=True, reblog_info=True).collect()
    client.blog("staff").posts(type="photo", offset=40).collect()
    client.post("staff", 7, reblog_info=True).collect()
    plain, legacy, photo, single = transport.requests
    assert plain.params == {"limit": "20", "npf": "true", "api_key": "the-api-key"}
    assert legacy.params == {
        "limit": "20",
        "filter": "raw",
        "notes_info": "true",
        "reblog_info": "true",
        "api_key": "the-api-key",
    }
    assert photo.url == "https://api.tumblr.com/v2/blog/staff/posts/photo"
    assert photo.params["offset"] == "40"
    assert single.url == "https://api.tumblr.com/v2/blog/staff/posts"
    assert single.params == {
        "id": "7",
        "npf": "true",
        "reblog_info": "true",
        "api_key": "the-api-key",
    }
    with pytest.raises(ConfigurationError, match="npf has to be false"):
        client.blog("staff").posts(filter="text")
    with pytest.raises(ConfigurationError, match="npf has to be false"):
        client.tagged("gif", filter="text")


def test_order_is_called_sort_by_the_api():
    client, transport, _ = offline(*[ok({"posts": []}) for _ in range(3)])
    blog = client.blog("staff")
    blog.posts().collect()
    blog.posts(order="asc").collect()
    blog.posts(sort="asc").collect()
    assert [request.params.get("sort") for request in transport.requests] == [None, "asc", "asc"]
    assert all("order" not in request.params for request in transport.requests)


def test_times_become_unix_seconds():
    client, transport, _ = offline(*[ok({"posts": []}) for _ in range(3)], ok([]))
    blog = client.blog("staff")
    blog.posts(since="2025-01-01", until=datetime(2026, 1, 1, tzinfo=UTC)).collect()
    blog.posts(since=datetime(2025, 1, 1), until=date(2026, 1, 1)).collect()
    blog.likes(since="1735689600", until=1767225600.9).collect()
    client.tagged("gif", until="2026-01-01T00:00:00+00:00").collect()
    for sent in transport.requests[:3]:
        assert (sent.params["before"], sent.params["after"]) == ("1767225600", "1735689600")
    assert transport.requests[3].params["before"] == "1767225600"


def test_blogs_can_be_named_in_several_ways():
    names = {
        "staff": "staff",
        " @staff ": "staff",
        "staff.tumblr.com": "staff.tumblr.com",
        "staff.tumblr.com/post/1/a-post": "staff.tumblr.com",
        "https://staff.tumblr.com/post/1/a-post": "staff.tumblr.com",
        "https://www.davidslog.com/": "www.davidslog.com",
        "https://www.tumblr.com/staff": "staff",
        "https://www.tumblr.com/@staff/123": "staff",
        "https://www.tumblr.com/blog/staff": "staff",
        "https://www.tumblr.com/blog/view/staff/123": "staff",
        STAFF_UUID: STAFF_UUID,
    }
    client, transport, _ = offline(*[ok({"blog": {}}) for _ in names])
    for given in names:
        client.blog(given).collect()
    urls = [sent.url for sent in transport.requests]
    assert urls == [f"https://api.tumblr.com/v2/blog/{name}/info" for name in names.values()]
    with pytest.raises(ConfigurationError, match="does not name a blog"):
        client.blog("https://www.tumblr.com/")
    for nothing in ("", "  ", "@"):
        with pytest.raises(ConfigurationError, match="a name is empty"):
            client.blog(nothing)


def test_a_post_that_is_not_there():
    # The API answers 404 for an unknown id. An empty list would mean the same.
    client, _, _ = offline(ok({"blog": {"name": "staff"}, "posts": [], "total_posts": 0}))
    with pytest.raises(NotFoundError, match="no such post"):
        client.post("staff", 5).collect()
    client, _, _ = offline(ok({}))
    with pytest.raises(NotFoundError, match="no such blog"):
        client.blog("staff").collect()


def test_notes_are_asked_of_each_post_by_blog_and_id():
    posts = [
        {"id": 11, "id_string": "11", "blog_name": "one"},
        # Trail items and some embedded posts name the blog only in an object.
        {"id": 22, "blog": {"name": "two"}},
    ]
    link = next_link(
        "blog/one/notes", mode="conversation", id="11", before_timestamp="1785514970566354"
    )
    client, transport, _ = offline(
        ok(posts),
        ok({"notes": [{"type": "reply"}], "rollup_notes": [{"notes": []}], "_links": link}),
        ok({"notes": [{"type": "reblog"}]}),
        ok({"notes": [{"type": "reply"}]}),
    )
    notes = client.tagged("x").notes(mode="conversation").with_parent("post").collect()
    assert notes == [
        {"type": "reply", "post": "11"},
        {"type": "reblog", "post": "11"},
        {"type": "reply", "post": "22"},
    ]
    _, first, second, third = transport.requests
    assert first.url == "https://api.tumblr.com/v2/blog/one/notes"
    assert first.params == {"id": "11", "mode": "conversation", "api_key": "the-api-key"}
    # In conversation mode the cursor is in microseconds and goes back as it came.
    assert second.params["before_timestamp"] == "1785514970566354"
    assert third.url == "https://api.tumblr.com/v2/blog/two/notes"
    assert third.params["id"] == "22"


def test_tagged_asks_for_what_came_before_the_last_post():
    client, transport, _ = offline(
        ok([{"id": 3, "timestamp": 300}, {"id": 2, "timestamp": 200}]),
        ok([{"id": 1, "timestamp": 100}]),
        ok([]),
        page_size=2,
    )
    assert [post["id"] for post in client.tagged("a tag")] == [3, 2, 1]
    assert transport.requests[0].url == "https://api.tumblr.com/v2/tagged"
    assert transport.requests[0].params == {
        "tag": "a tag",
        "limit": "2",
        "npf": "true",
        "api_key": "the-api-key",
    }
    assert [sent.params.get("before") for sent in transport.requests] == [None, "200", "100"]


def test_a_featured_tag_is_paged_by_when_its_posts_were_featured():
    client, transport, _ = offline(
        ok([{"id": 9, "timestamp": 50, "featured_timestamp": 900}]),
        ok([{"id": 8, "timestamp": 70, "featured_timestamp": 800}]),
        ok([]),
    )
    assert [post["id"] for post in client.tagged("gif")] == [9, 8]
    assert [sent.params.get("before") for sent in transport.requests] == [None, "900", "800"]


def tagged_ways(client: Tumblr) -> dict[str, Query]:
    """The tag ``x`` read with ``tagged()`` and with ``paginate()``."""
    return {
        "tagged": client.tagged("x"),
        "paginate": client.paginate("tagged", params={"tag": "x"}),
    }


@pytest.mark.parametrize("way", ["tagged", "paginate"])
def test_tagged_does_not_repeat_a_post_across_a_page_boundary(way):
    # Tumblr does not always return a page in time order, so "before the
    # last post" can bring back an earlier one.
    client, transport, _ = offline(
        ok([{"id": 3, "timestamp": 300}, {"id": 1, "timestamp": 100}, {"id": 2, "timestamp": 200}]),
        ok([{"id": 1, "timestamp": 100}, {"id": 0, "timestamp": 50}]),
        ok([]),
    )
    assert [post["id"] for post in tagged_ways(client)[way]] == [3, 1, 2, 0]
    assert [sent.params.get("before") for sent in transport.requests] == [None, "200", "50"]


@pytest.mark.parametrize("way", ["tagged", "paginate"])
def test_tagged_does_not_repeat_a_post_that_comes_back_pages_later(way):
    # A post older than the rest of its page comes back once the cursor
    # reaches its time, however many pages that takes.
    client, transport, _ = offline(
        ok([{"id": 9, "timestamp": 900}, {"id": 1, "timestamp": 100}, {"id": 8, "timestamp": 800}]),
        ok([{"id": 7, "timestamp": 700}, {"id": 6, "timestamp": 600}]),
        ok([{"id": 5, "timestamp": 500}, {"id": 1, "timestamp": 100}, {"id": 0, "timestamp": 50}]),
        ok([]),
    )
    assert [post["id"] for post in tagged_ways(client)[way]] == [9, 1, 8, 7, 6, 5, 0]
    assert [sent.params.get("before") for sent in transport.requests] == [
        None,
        "800",
        "600",
        "50",
    ]


def test_tagged_stops_when_a_page_brings_nothing_new():
    page = [{"id": 2, "timestamp": 200}, {"id": 1, "timestamp": 100}]
    client, transport, _ = offline(ok(page), ok([{"id": 1, "timestamp": 100}]))
    assert [post["id"] for post in client.tagged("x")] == [2, 1]
    assert len(transport.requests) == 2

    # A cursor that would not move back ends the query too.
    client, transport, _ = offline(ok(page), ok([{"id": 5, "timestamp": 500}]))
    assert [post["id"] for post in client.tagged("x")] == [2, 1, 5]
    assert len(transport.requests) == 2


def test_tagged_keeps_its_limit_and_resumes_exactly():
    pages = [
        [{"id": 4, "timestamp": 400}, {"id": 2, "timestamp": 200}, {"id": 3, "timestamp": 300}],
        [{"id": 2, "timestamp": 200}, {"id": 1, "timestamp": 100}],
        [{"id": 0, "timestamp": 50}],
    ]
    client, transport, _ = offline(*[ok(page) for page in pages])
    query = client.tagged("x", limit=5)
    assert [post["id"] for post in query] == [4, 2, 3, 1, 0]
    assert len(transport.requests) == 3

    # Stop on the last post of the first page, then carry on from the checkpoint.
    client, transport, _ = offline(ok(pages[0]), ok(pages[1]), ok(pages[2]))
    query = client.tagged("x", limit=5)
    iterator = iter(query)
    assert [next(iterator)["id"] for _ in range(3)] == [4, 2, 3]
    checkpoint = json.loads(json.dumps(iterator.checkpoint))
    # The next page asks for posts before 300, which can bring back 2 and 3 but not 4.
    assert checkpoint["inner"]["carry"] == {"2": 200, "3": 300}
    assert [post["id"] for post in query.resume(checkpoint)] == [1, 0]
    assert [sent.params.get("before") for sent in transport.requests] == [None, "300", "100"]

    # Stop in the middle of a page: resuming fetches that page again and skips what was given.
    client, transport, _ = offline(ok(pages[0]), ok(pages[0]), ok(pages[1]), ok(pages[2]))
    query = client.tagged("x", limit=4)
    iterator = iter(query)
    assert next(iterator)["id"] == 4
    assert [post["id"] for post in query.resume(iterator.checkpoint)] == [2, 3, 1]


def test_tagged_stopped_by_its_limit_continues_when_the_limit_is_raised(tmp_path):
    posts = [{"id": n, "timestamp": 1000 - n} for n in range(10)]

    def answer(request):
        before = int(request.params.get("before", 10_000))
        older = [post for post in posts if post["timestamp"] < before]
        return ok(older[: int(request.params["limit"])])

    transport = MockTransport(answer)
    client = Tumblr("the-api-key", transport=transport)
    instant(client)
    progress = tmp_path / "tagged.json"

    def run(limit: int) -> list[int]:
        query = client.tagged("x", limit=limit, api_key="a-made-up-key")
        return [post["id"] for post in query.resumable(progress)]

    assert run(2) == [0, 1]
    assert "a-made-up-key" not in progress.read_text()
    transport.requests.clear()
    assert run(4) == [2, 3]
    assert [sent.params["before"] for sent in transport.requests] == ["999"]
    transport.requests.clear()
    assert run(4) == []
    assert transport.requests == []


def test_tagged_refuses_a_checkpoint_of_another_query():
    client, transport, _ = offline()
    for other in ({"skip": 3}, {"parent": None, "child": None}):
        with pytest.raises(ConfigurationError, match="a paged step cannot continue"):
            client.tagged("x").resume({"inner": other, "count": 3}).collect()
    assert transport.requests == []


def test_generic_pagination_reads_every_shape_of_list():
    # Search and community timelines keep the list and the link one level down.
    link = next_link("timeline/search", query="x", limit="1", cursor="c2")
    client, transport, _ = offline(
        ok({"timeline": {"elements": [{"id": 1}], "_links": link}, "psa": None}),
        ok({"timeline": {"elements": [{"id": 2}]}}),
    )
    found = client.paginate("timeline/search", params={"query": "x", "limit": 1}).collect()
    assert found == [{"id": 1}, {"id": 2}]
    assert transport.requests[1].params["cursor"] == "c2"

    # The tagged endpoint answers with a bare list.
    client, transport, _ = offline(ok([{"id": 7, "timestamp": 70}]), ok([]))
    assert client.paginate("tagged", params={"tag": "x"}).collect() == [{"id": 7, "timestamp": 70}]
    assert transport.requests[1].params["before"] == "70"

    # A single object is one item.
    client, _, _ = offline(ok({"tumblelog_count": 5}), ok({"blog": {"name": "staff"}}))
    assert client.paginate("stats").collect() == [{"tumblelog_count": 5}]
    assert client.paginate("blog/staff/info").collect() == [{"name": "staff"}]


def test_query_types():
    client = Tumblr("key")
    assert isinstance(client.blog("staff"), Blogs)
    assert isinstance(client.blog("staff").posts(), Posts)
    assert isinstance(client.blog("staff").likes(), Posts)
    assert isinstance(client.post("staff", 1), Posts)
    assert isinstance(client.tagged("gif"), Posts)
    assert isinstance(client.tagged("gif").notes(), Query)


@pytest.mark.parametrize(
    ("fields", "sent"),
    [
        (None, None),
        ("title", "name,title"),
        (["title", "name"], "title,name"),
        ("url,name", "url,name"),
    ],
)
def test_several_blogs_always_have_the_name_that_their_steps_need(fields, sent):
    blog = json_response({"meta": {"status": 200}, "response": {"blog": {"name": "a"}}})
    client, transport, _ = offline(blog, blog)
    client.blogs("a,b", fields=fields).collect()
    assert [request.params.get("fields[blogs]") for request in transport.requests] == [sent] * 2


def test_blogs_with_a_uuid_are_told_apart_by_case():
    blog = json_response({"meta": {"status": 200}, "response": {"blog": {"name": "a"}}})
    client, transport, _ = offline(blog, blog)
    client.blogs(["t:abC", "t:abc", "t:abC"]).collect()
    assert len(transport.requests) == 2
