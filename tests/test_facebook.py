"""Facebook.

The first half replays cassettes. The recordings among them stay on the
maintainer's machine and are not in git; without them those tests are skipped.
The token in ``.env`` in December 2026 is a basic user token: it has only the
``public_profile`` permission and its user manages no Page. What that token can
do, and the API's refusals of what it cannot, are recorded from the live API
(``test_me`` to ``test_an_unknown_field``). ``ANONYMISE`` replaces the token
owner's own profile in them, and the commenters and other people in any later
recording.

The rest read a Page that the token's user manages, and their cassettes were
written by hand from Meta's documented response shapes. They are in
``tests/handwritten``, except that of ``test_search_pages``, which holds
Meta's sample answer and is not in git. Recording them needs a user token with
``pages_show_list``, ``pages_read_engagement``, ``pages_read_user_content`` and
``read_insights``, whose first managed Page has four posts or more, a comment
with a reply on its newest post, an uploaded photo in an album and a video. ``test_search_pages`` also needs an app with Page
Public Content Access. Record one test at a time by node id (``pytest
"tests/test_facebook.py::test_page" --record``). The recording is then used
instead of the cassette written by hand, which stays as it is.

The second half uses hand-written responses, most of them error bodies copied
from the real API, for what cannot be recorded on demand.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
    ServerError,
)
from socialreaper.platforms.facebook import (
    Albums,
    Comments,
    Facebook,
    Nodes,
    Pages,
    Photos,
    Posts,
    Videos,
)
from socialreaper.testing import MockTransport, instant, json_response

from .anonymiser import Anonymiser, Rule

GRAPH = "https://graph.facebook.com/v27.0"

#: Meta's own Page, by username and by id.
META = "facebook"
META_ID = "20531316728"

#: Fields that only a person has.
PERSON_ONLY = frozenset(
    {
        "first_name",
        "last_name",
        "middle_name",
        "short_name",
        "name_format",
        "email",
        "birthday",
        "gender",
        "age_range",
        "hometown",
    }
)
#: Everything a person's object can hold, as the token's own user, the author
#: of a comment (``from``), a reviewer or someone tagged (``message_tags``).
PERSON = PERSON_ONLY | {"id", "name", "picture", "link", "location", "type", "offset", "length"}
#: Fields that only a Page has.
PAGE_ONLY = frozenset(
    {"category", "category_list", "fan_count", "followers_count", "tasks", "verification_status"}
)


def is_person(item: Mapping[str, Any]) -> bool:
    """Whether an object is a person, or may be one.

    Authors are bare ``{"id", "name"}`` objects whether they are people or
    Pages, so a Page that the test did not ask for is taken for a person. The
    categories in a Page's ``category_list`` have the same shape and short ids.
    """
    if "id" not in item:
        return False
    if PERSON_ONLY & item.keys():
        return True
    return "name" in item and item.keys() <= PERSON and len(str(item["id"])) > 8


ANONYMISE = Anonymiser(
    # The token's own user, who is the maintainer, and everyone who comments.
    Rule(
        is_person,
        ids=["id"],
        names=["name", "first_name", "last_name", "middle_name", "short_name"],
        urls=["link", "picture.data.url"],
        clear=["email", "birthday", "gender", "age_range", "hometown", "location"],
    ),
    # Pages, such as those the token's user manages. Meta's own are kept.
    Rule(
        lambda item: "id" in item and bool(PAGE_ONLY & item.keys()),
        ids=["id"],
        handles=["username"],
        names=["name"],
        text=["about", "description", "bio"],
        urls=["link", "website", "picture.data.url", "cover.source"],
        clear=["emails", "phone", "location", "single_line_address"],
    ),
    # Posts, comments and recommendations.
    Rule(
        lambda item: "id" in item and bool({"message", "story", "review_text"} & item.keys()),
        owner="from",
        ids=["id"],
        text=["message", "story", "review_text", "description"],
        urls=["permalink_url", "full_picture", "picture", "attachment.url"],
        clear=["message_tags", "story_tags", "with_tags", "to", "place", "attachment.media"],
    ),
    # Photos and videos.
    Rule(
        lambda item: "id" in item and bool({"images", "source", "embed_html"} & item.keys()),
        owner="from",
        ids=["id"],
        text=["name", "title", "description"],
        urls=["link", "permalink_url", "picture", "source", "images.source"],
        clear=["embed_html"],
    ),
    keep=[META, META_ID],
)


@pytest.fixture
def facebook(make_client) -> Facebook:
    return make_client(
        Facebook, anonymise=ANONYMISE, access_token="test-token", fixed={"page_size": 2}
    )


@pytest.fixture
def page_id(facebook, first) -> str:
    """The first Page the token's user manages, which most recorded tests read."""
    page = first(facebook.my_pages(limit=1))
    if page is None:
        # Under --record, save no recording of this answer.
        cassette = getattr(facebook._transport, "cassette", None)
        if cassette is not None:
            cassette.interactions.clear()
        pytest.skip("the token's user manages no Page")
    return page["id"]


def as_page(client: Facebook, page_id: str, mode: str) -> Facebook:
    if mode == "sync":
        return client.as_page(page_id)
    return asyncio.run(client.aas_page(page_id))


@pytest.fixture
def own(facebook, page_id, mode) -> Facebook:
    """A client with the Page's own token, which most of a Page is only given to."""
    return as_page(facebook, page_id, mode)


def recorded_paths(client: Facebook) -> list[str]:
    """The paths of the requests a replayed test could draw on."""
    cassette = client._transport.cassette
    return [i["request"]["url"].removeprefix(GRAPH + "/") for i in cassette.interactions]


def test_me(facebook, first):
    # Any user token reads its own user. A field that needs a permission the
    # token lacks (birthday needs user_birthday) is left out, not refused.
    fields = ["id", "name", "first_name", "short_name", "picture", "birthday"]
    me = first(facebook.me(fields=fields))
    assert set(me) == {"id", "name", "first_name", "short_name", "picture"}
    assert {"url", "width", "height", "is_silhouette"} <= me["picture"]["data"].keys()


def test_what_is_not_granted_comes_back_empty(facebook, collect):
    permissions = collect(facebook.paginate("me/permissions"))
    assert all(set(permission) == {"permission", "status"} for permission in permissions)
    granted = {p["permission"] for p in permissions if p["status"] == "granted"}
    assert "public_profile" in granted
    # Lists that need a permission the token lacks are empty, not refused.
    if "pages_show_list" not in granted:
        assert collect(facebook.my_pages()) == []
    if "user_posts" not in granted:
        assert collect(facebook.me().edge("posts", limit=2)) == []


def test_page_picture(facebook, first):
    # The one read of a Page that needs no permission, or no token at all.
    # Its ``data`` is an object, not a list.
    by_name = first(facebook.page(META).edge("picture"))
    assert {"url", "width", "height", "is_silhouette"} <= by_name.keys()
    by_id = first(facebook.page(META_ID).edge("picture"))
    assert urlsplit(by_id["url"]).path == urlsplit(by_name["url"]).path


def test_missing_page(facebook, first):
    with pytest.raises(NotFoundError, match="does not exist") as caught:
        first(facebook.page("socialreaper_no_such_page_x9"))
    assert caught.value.code == 100
    assert caught.value.response.json()["error"]["error_subcode"] == 33


def test_pages_are_refused_without_page_access(facebook, first, collect):
    # Without pages_read_engagement on a Page the user manages, or Page Public
    # Content Access, every Page is refused, by username or by id.
    with pytest.raises(ForbiddenError, match="'Page Public Content Access' feature") as caught:
        first(facebook.page(META, fields=["id", "name", "fan_count"]))
    # 100 for a token without permissions, 10 for one that can read a Page of its own.
    assert caught.value.code in (10, 100)
    assert caught.value.status == 400
    with pytest.raises(ForbiddenError, match="'pages_read_engagement' permission"):
        collect(facebook.page(META_ID).posts(limit=2))


def test_search_pages_is_refused(facebook, collect):
    # Without Page Public Content Access or Page Public Metadata Access.
    with pytest.raises(ForbiddenError, match="Authorization Error") as caught:
        collect(facebook.search_pages("Facebook", fields=["id", "name"], limit=2))
    assert caught.value.code == 100


def test_an_unknown_field(facebook, first):
    with pytest.raises(BadRequestError, match="nonexisting field") as caught:
        first(facebook.me(fields=["id", "no_such_field"]))
    assert caught.value.code == 100


def test_my_pages(facebook, collect):
    pages = collect(facebook.my_pages(limit=2))
    assert 0 < len(pages) <= 2
    assert all({"id", "name", "category", "tasks"} <= page.keys() for page in pages)
    assert not any("access_token" in page for page in pages)


def test_page(facebook, page_id, first):
    page = first(facebook.page(page_id, fields=["id", "name", "category", "fan_count", "link"]))
    assert page["id"] == page_id
    assert {"name", "category", "fan_count", "link"} <= page.keys()


def test_posts_follow_pages(own, page_id, collect, mode):
    posts = collect(own.page(page_id).posts(fields=["id", "message", "created_time"], limit=3))
    assert len(posts) == 3
    assert len({post["id"] for post in posts}) == 3
    assert all("created_time" in post for post in posts)
    if mode == "sync" and hasattr(own._transport, "cassette"):
        # Two pages of posts. Of the Page itself only the token was fetched.
        posts_path = f"{page_id}/posts"
        assert recorded_paths(own) == ["me/accounts", page_id, posts_path, posts_path]


def test_feed_and_tagged(own, page_id, collect):
    page = own.page(page_id)
    feed = collect(page.feed(fields=["id", "is_published"], limit=2))
    assert 0 < len(feed) <= 2
    assert all("is_published" in post for post in feed)
    assert isinstance(collect(page.tagged(limit=2)), list)


def test_posts_chain_to_comments_and_replies(own, page_id, collect):
    posts = own.page(page_id).posts(limit=2)
    comments = collect(
        posts.comments(fields=["id", "message", "comment_count"], limit=2).with_parent("post_id")
    )
    assert 0 < len(comments) <= 4
    assert all({"id", "message", "post_id"} <= comment.keys() for comment in comments)
    replies = collect(posts.comments(limit=2).replies(fields=["id", "message", "parent"], limit=2))
    assert replies
    assert all(reply["parent"]["id"] in {c["id"] for c in comments} for reply in replies)


def test_post_comment_and_reactions(own, page_id, first, collect):
    newest = first(own.page(page_id).posts(limit=1))
    counts = ["reactions.summary(total_count)", "comments.summary(true)"]
    post = first(own.post(newest["id"], fields=["id", "message", "permalink_url", *counts]))
    assert post["id"] == newest["id"]
    assert post["reactions"]["summary"]["total_count"] >= 0
    assert post["comments"]["summary"]["total_count"] >= 1
    assert isinstance(collect(own.post(post["id"]).reactions(limit=2)), list)

    listed = first(own.post(post["id"]).comments(limit=1))
    comment = first(own.comment(listed["id"], fields=["id", "message", "like_count"]))
    assert comment["id"] == listed["id"]
    assert "like_count" in comment
    assert isinstance(collect(own.comment(comment["id"]).reactions(limit=2)), list)


def test_photos_and_albums(own, page_id, first, collect):
    page = own.page(page_id)
    photos = collect(page.photos(fields=["id", "created_time", "link"], limit=2))
    assert 0 < len(photos) <= 2
    photo = first(own.photo(photos[0]["id"], fields=["id", "images"]))
    assert photo["id"] == photos[0]["id"]
    assert {"source", "width", "height"} <= photo["images"][0].keys()
    assert isinstance(collect(own.photo(photo["id"]).comments(limit=2)), list)

    albums = collect(page.albums(fields=["id", "name", "count"], limit=2))
    assert albums
    assert all("name" in album for album in albums)
    album = first(own.album(albums[0]["id"], fields=["id", "name", "link"]))
    assert album["id"] == albums[0]["id"]
    in_album = collect(page.albums(limit=1).photos(limit=2).with_parent("album_id"))
    assert in_album
    assert all(photo["album_id"] == albums[0]["id"] for photo in in_album)
    assert isinstance(collect(own.album(album["id"]).comments(limit=1)), list)


def test_videos(facebook, page_id, first, collect):
    videos = collect(facebook.page(page_id).videos(fields=["id", "title", "length"], limit=1))
    assert len(videos) == 1
    video = first(facebook.video(videos[0]["id"], fields=["id", "permalink_url", "created_time"]))
    assert video["id"] == videos[0]["id"]
    assert "permalink_url" in video
    assert isinstance(collect(facebook.video(video["id"]).comments(limit=2)), list)


def test_insights(facebook, page_id, mode, first, collect):
    # Insights are only given to the Page's own token.
    client = as_page(facebook, page_id, mode)
    metrics = collect(
        client.page(page_id).insights(
            ["page_follows", "page_media_view"],
            period="day",
            since="2026-11-01",
            until="2026-11-04",
        )
    )
    assert {metric["name"] for metric in metrics} == {"page_follows", "page_media_view"}
    assert all(metric["period"] == "day" for metric in metrics)
    assert all({"value", "end_time"} <= value.keys() for m in metrics for value in m["values"])

    post = first(client.page(page_id).posts(limit=1))
    (views,) = collect(client.post(post["id"]).insights("post_media_view"))
    assert views["name"] == "post_media_view"
    assert views["period"] == "lifetime"


def test_as_page(facebook, page_id, mode, first):
    client = as_page(facebook, page_id, mode)
    assert isinstance(client, Facebook)
    assert client is not facebook
    assert client.page_size == facebook.page_size
    # A Page token is the Page.
    assert first(client.me())["id"] == page_id


def test_search_pages(facebook, collect):
    fields = ["id", "name", "link", "location"]
    pages = collect(facebook.search_pages("Facebook", fields=fields, limit=2))
    assert 0 < len(pages) <= 2
    assert all({"id", "name", "link"} <= page.keys() for page in pages)


def test_node_and_edge(own, page_id, first, collect):
    node = first(own.node(page_id, fields=["id", "name"]))
    assert node["id"] == page_id
    published = own.node(page_id).edge("published_posts", fields=["id"], limit=2)
    assert len(collect(published)) == 2
    attachments = collect(published.edge("attachments", limit=1).with_parent("post_id"))
    assert all({"type", "post_id"} <= attachment.keys() for attachment in attachments)


def test_generic_calls(own, page_id, fetch, collect):
    body = fetch(own, page_id, params={"fields": "id,name"})
    assert body["id"] == page_id
    posts = collect(own.paginate(f"{page_id}/posts", params={"limit": 2}, limit=3))
    assert len(posts) == 3


def test_resume_part_way_through(own, page_id):
    query = own.page(page_id).posts(limit=4)
    everything = [post["id"] for post in query]
    iterator = iter(query)
    taken = [next(iterator)["id"] for _ in range(3)]
    rest = [post["id"] for post in query.resume(iterator.checkpoint)]
    assert taken + rest == everything


# -- hand-written responses ----------------------------------------------------

# Error bodies marked "live" were returned by graph.facebook.com in December
# 2026. The rest are quoted from Meta's documentation. The trace ids and
# the times in them are invented.

EXPIRED = {  # live
    "error": {
        "message": "Error validating access token: Session has expired on Thursday, 01-Jan-26 "
        "00:00:00 PST. The current time is Friday, 02-Jan-26 00:00:00 PST.",
        "type": "OAuthException",
        "code": 190,
        "error_subcode": 463,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
INVALIDATED = {  # live
    "error": {
        "message": "Error validating access token: The session has been invalidated because the "
        "user changed their password or Facebook has changed the session for security reasons.",
        "type": "OAuthException",
        "code": 190,
        "error_subcode": 460,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
MALFORMED = {  # live
    "error": {
        "message": "Malformed access token",
        "type": "OAuthException",
        "code": 190,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
NO_TOKEN = {  # live
    "error": {
        "message": "An active access token must be used to query information about the "
        "current user.",
        "type": "OAuthException",
        "code": 2500,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
MISSING = {  # live
    "error": {
        "message": "Unsupported get request. Object with ID '1' does not exist, cannot be "
        "loaded due to missing permissions, or does not support this operation. Please read "
        "the Graph API documentation at https://developers.facebook.com/docs/graph-api",
        "code": 100,
        "type": "GraphMethodException",
        "error_subcode": 33,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
USER_TOKEN = {  # live
    "error": {
        "message": "Invalid OAuth 2.0 Access Token",
        "type": "OAuthException",
        "code": 190,
        "error_subcode": 2069032,
        "is_transient": False,
        "error_user_title": "User Access Token Is Not Supported",
        "error_user_msg": "A Page access token is required for this call for the new Pages "
        "experience.",
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
NO_APP = {  # live
    "error": {
        "message": "(#200) Provide valid app ID",
        "type": "OAuthException",
        "code": 200,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
REMOVED_PARAMETER = {  # live
    "error": {
        "message": "The date_format query parameter is deprecated in v26.0+.",
        "type": "FacebookApiException",
        "code": 100,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
UNKNOWN_PATH = {  # live
    "error": {
        "message": "Unknown path components: /facebook/picture",
        "type": "OAuthException",
        "code": 2500,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
# Quoted in Meta's developer community from older versions. Today a Page is
# refused with code 100 instead (test_pages_are_refused_without_page_access).
NO_FEATURE = {
    "error": {
        "message": "(#10) To use 'Page Public Content Access', your use of this endpoint must "
        "be reviewed and approved by Facebook. To submit this 'Page Public Content Access' "
        "feature for review please read our documentation on reviewable features: "
        "https://developers.facebook.com/docs/apps/review.",
        "type": "OAuthException",
        "code": 10,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
NO_PERMISSION = {  # documented
    "error": {
        "message": "(#283) That action requires the extended permission pages_read_engagement "
        "and/or pages_read_user_content and/or pages_manage_ads and/or pages_manage_metadata",
        "type": "OAuthException",
        "code": 283,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
PAGE_THROTTLED = {  # documented
    "error": {
        "message": "(#80001) There have been too many calls to this Page account. Wait a bit "
        "and try again. For more info, please refer to "
        "https://developers.facebook.com/docs/graph-api/overview/rate-limiting.",
        "type": "OAuthException",
        "code": 80001,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
USER_THROTTLED = {  # documented
    "error": {
        "message": "(#32) Page request limit reached",
        "type": "OAuthException",
        "code": 32,
        "fbtrace_id": "AbCdEfGhIjKlMnOpQrStUvW",
    }
}
TOO_DEEP = {  # documented
    "error": {
        "message": "(#100) The After Cursor specified exceeds the max limit supported by this "
        "endpoint",
        "type": "OAuthException",
        "code": 100,
    }
}
APP_USAGE = '{"call_count":%d,"total_cputime":25,"total_time":25}'


def page_usage(minutes: int) -> dict[str, str]:
    usage = (
        '{"108412345678901":[{"type":"pages","call_count":100,"total_cputime":25,'
        '"total_time":25,"estimated_time_to_regain_access":%d}]}'
    )
    return {"X-Business-Use-Case-Usage": usage % minutes}


def offline(*responses, **options) -> tuple[Facebook, MockTransport]:
    transport = MockTransport(list(responses))
    client = Facebook("the-token", transport=transport, **options)
    instant(client)
    return client, transport


def sleeps(client: Facebook) -> list[float]:
    return client._sleep.__self__.sleeps


def test_the_token_goes_in_a_header():
    client, transport = offline(json_response({"id": "1", "name": "Someone"}))
    assert client.me().collect() == [{"id": "1", "name": "Someone"}]
    (request,) = transport.requests
    assert request.url == f"{GRAPH}/me"
    assert request.params == {}
    assert request.headers["Authorization"] == "Bearer the-token"


def test_an_app_secret_adds_its_proof():
    client, transport = offline(json_response({"id": "1"}), app_secret="the-secret")
    client.me().collect()
    (request,) = transport.requests
    # HMAC-SHA256 of the token keyed with the secret, worked out with openssl.
    proof = "f5b09c8acdb18571cae3e66edf0f48355330da5a725eb5361f27207a386398f0"
    assert request.params == {"appsecret_proof": proof}
    assert request.headers["Authorization"] == "Bearer the-token"


def test_the_app_secret_can_come_from_the_environment():
    transport = MockTransport([json_response({"id": "1"})])
    environ = {
        "SOCIALREAPER_FACEBOOK_ACCESS_TOKEN": "the-token",
        "SOCIALREAPER_FACEBOOK_APP_SECRET": "the-secret",
    }
    Facebook.from_env(environ=environ, transport=transport).me().collect()
    (request,) = transport.requests
    proof = "f5b09c8acdb18571cae3e66edf0f48355330da5a725eb5361f27207a386398f0"
    assert request.params == {"appsecret_proof": proof}


def test_the_proof_is_of_the_token_that_is_sent():
    transport = MockTransport([json_response({"id": "1"})])
    client = Facebook("the-token\n", app_secret=" the-secret\n", transport=transport)
    client.me().collect()
    (request,) = transport.requests
    proof = "f5b09c8acdb18571cae3e66edf0f48355330da5a725eb5361f27207a386398f0"
    assert request.params == {"appsecret_proof": proof}
    assert request.headers["Authorization"] == "Bearer the-token"


def test_the_version_is_part_of_the_path():
    client, transport = offline(*[json_response({"id": "1"}) for _ in range(3)], api_version="26.0")
    client.me().collect()
    client.fetch("v25.0/me")
    client.fetch("/me")
    urls = [request.url for request in transport.requests]
    assert urls == [
        "https://graph.facebook.com/v26.0/me",
        "https://graph.facebook.com/v25.0/me",
        "https://graph.facebook.com/v26.0/me",
    ]


def test_a_retired_version_is_reported_once(caplog):
    # Live: a call to v2.9 was answered with "facebook-api-version: v21.0".
    answer = json_response({"id": "1"}, headers={"facebook-api-version": "v21.0"})
    client, _ = offline(answer, answer, api_version="v2.9")
    with caplog.at_level(logging.WARNING, logger="socialreaper"):
        client.me().collect()
        client.me().collect()
    warnings = [record.getMessage() for record in caplog.records]
    assert warnings == [
        "facebook: asked for Graph API v2.9 and was answered by v21.0; "
        "set the API version to a current one"
    ]


def test_arguments_are_checked():
    with pytest.raises(ConfigurationError):
        Facebook("")
    client, transport = offline()
    with pytest.raises(ConfigurationError, match="not a URL"):
        client.page("https://www.facebook.com/MetaforDevelopers")
    assert transport.requests == []


@pytest.mark.parametrize(("body", "status"), [(EXPIRED, 400), (EXPIRED, 401), (INVALIDATED, 401)])
def test_an_expired_token(body, status):
    # Live: 400 when the token is a query parameter, 401 when it is a header.
    client, transport = offline(json_response(body, status))
    with pytest.raises(AuthenticationError, match="Error validating access token") as caught:
        client.me().collect()
    assert caught.value.code == 190
    assert caught.value.status == status
    assert "the-token" not in str(caught.value)
    assert len(transport.requests) == 1


def test_an_expired_token_is_refused_even_for_a_picture():
    # Live: the picture edge needs no token at all, yet a dead one is refused there too.
    client, _ = offline(json_response(EXPIRED, 401))
    with pytest.raises(AuthenticationError, match="Session has expired") as caught:
        client.page(META).edge("picture").collect()
    assert caught.value.response.json()["error"]["error_subcode"] == 463


@pytest.mark.parametrize("body", [MALFORMED, NO_TOKEN])
def test_other_bad_tokens(body):
    client, _ = offline(json_response(body, 400))
    with pytest.raises(AuthenticationError):
        client.me().collect()


def test_a_user_token_where_the_page_token_is_needed():
    client, _ = offline(json_response(USER_TOKEN, 400))
    with pytest.raises(AuthenticationError, match=r"Page access token is required .*as_page\(\)"):
        client.page("1").posts().collect()


def test_a_missing_object():
    client, _ = offline(json_response(MISSING, 400))
    with pytest.raises(NotFoundError, match="does not exist") as caught:
        client.node("1").collect()
    assert caught.value.code == 100
    assert caught.value.status == 400


@pytest.mark.parametrize(
    ("body", "status"), [(NO_APP, 403), (NO_FEATURE, 400), (NO_PERMISSION, 400)]
)
def test_what_the_token_may_not_read(body, status):
    client, transport = offline(json_response(body, status))
    with pytest.raises(ForbiddenError) as caught:
        client.page("MetaforDevelopers").posts().collect()
    assert caught.value.code == body["error"]["code"]
    assert len(transport.requests) == 1


@pytest.mark.parametrize("body", [REMOVED_PARAMETER, UNKNOWN_PATH])
def test_a_bad_request(body):
    client, _ = offline(json_response(body, 400))
    with pytest.raises(BadRequestError) as caught:
        client.fetch("facebook/picture", params={"date_format": "U"})
    assert caught.value.code == body["error"]["code"]


def test_a_request_that_asks_for_too_much_is_not_retried():
    body = {
        "error": {
            "code": 1,
            "message": "Please reduce the amount of data you're asking for, then retry your "
            "request",
        }
    }
    client, transport = offline(json_response(body, 500))
    with pytest.raises(BadRequestError, match="reduce the amount of data"):
        client.page("1").posts().collect()
    assert len(transport.requests) == 1


def test_temporary_failures_are_retried():
    unknown = {"error": {"message": "An unknown error has occurred.", "type": "OAuthException"}}
    unknown["error"]["code"] = 1
    client, transport = offline(
        json_response(unknown, 500),
        json_response(text="<html>Bad Gateway</html>", status=502),
        json_response({"id": "1"}),
    )
    assert client.me().collect() == [{"id": "1"}]
    assert len(transport.requests) == 3

    client, _ = offline(*[json_response(unknown, 400) for _ in range(5)])
    with pytest.raises(ServerError, match="unknown error"):
        client.me().collect()


def test_a_page_throttle_waits_as_long_as_the_api_says():
    client, transport = offline(
        json_response(PAGE_THROTTLED, 400, page_usage(2)), json_response({"data": [{"id": "1_1"}]})
    )
    assert client.page("1").posts().collect() == [{"id": "1_1"}]
    assert sleeps(client) == [120.0]
    assert len(transport.requests) == 2


def test_a_throttle_without_a_time_waits_five_minutes():
    throttled = json_response(USER_THROTTLED, 400, {"X-App-Usage": APP_USAGE % 100})
    client, _ = offline(throttled, json_response({"data": [{"id": "1_1"}]}))
    assert client.page("1").posts().collect() == [{"id": "1_1"}]
    assert sleeps(client) == [300.0]


def test_a_throttle_longer_than_max_wait_is_raised():
    client, transport = offline(json_response(PAGE_THROTTLED, 400, page_usage(19)))
    with pytest.raises(RateLimitError, match="too many calls") as caught:
        client.page("1").posts().collect()
    assert caught.value.retry_after == 19 * 60
    assert caught.value.code == 80001
    assert sleeps(client) == []
    assert len(transport.requests) == 1


def test_used_up_allowance_delays_the_next_request():
    client, _ = offline(
        json_response({"id": "1"}, headers={"X-App-Usage": APP_USAGE % 28}),
        json_response({"id": "1"}, headers={"X-App-Usage": APP_USAGE % 100}),
        json_response({"id": "1"}),
    )
    client.me().collect()
    client.me().collect()
    assert sleeps(client) == []
    client.me().collect()
    assert sleeps(client) == [300.0]


def test_next_pages_come_from_the_cursor_not_the_link():
    link = f"{GRAPH}/1/posts?access_token=the-token&pretty=0&limit=2&after=QVFIUmx"
    client, transport = offline(
        json_response(
            {
                "data": [{"id": "1_1"}, {"id": "1_2"}],
                "paging": {"cursors": {"before": "QVFIUjF", "after": "QVFIUmx"}, "next": link},
            }
        ),
        # The last page still has cursors. A list ends where "next" is absent.
        json_response(
            {"data": [{"id": "1_3"}], "paging": {"cursors": {"before": "a", "after": "b"}}}
        ),
    )
    posts = client.page("1").posts(fields=["id"], limit=10).collect()
    assert [post["id"] for post in posts] == ["1_1", "1_2", "1_3"]
    first_request, second_request = transport.requests
    assert first_request.params == {"limit": "10", "fields": "id"}
    assert second_request.url == f"{GRAPH}/1/posts"
    assert second_request.params == {"limit": "10", "fields": "id", "after": "QVFIUmx"}


def test_time_based_pages_follow_the_link_without_its_token():
    link = (
        f"{GRAPH}/1/feed?access_token=a-token-in-the-link&pretty=0&limit=2"
        "&until=1619389766&since&__paging_token=enc_AdAamX&__previous"
    )
    client, transport = offline(
        json_response({"data": [{"id": "1_1"}], "paging": {"next": link}}),
        json_response({"data": []}),
    )
    assert client.page("1").feed().collect() == [{"id": "1_1"}]
    following = transport.requests[1]
    assert following.url == f"{GRAPH}/1/feed"
    assert following.params == {
        "pretty": "0",
        "limit": "2",
        "until": "1619389766",
        "since": "",
        "__paging_token": "enc_AdAamX",
        "__previous": "",
    }
    assert following.headers["Authorization"] == "Bearer the-token"


def test_time_based_pages_keep_the_base_url_and_the_headers():
    # The link names the production host, not the one the client was given.
    link = f"{GRAPH}/1/feed?access_token=a-token-in-the-link&limit=2&until=1619389766"
    link += "&__paging_token=enc_AdAamX"
    client, transport = offline(
        json_response({"data": [{"id": "1_1"}], "paging": {"next": link}}),
        json_response({"data": [{"id": "1_2"}]}),
        base_url="http://localhost:8080",
    )
    query = client.paginate("1/feed", params={"limit": 2}, headers={"Accept-Language": "en_GB"})
    assert query.collect() == [{"id": "1_1"}, {"id": "1_2"}]
    first, following = transport.requests
    assert first.url == following.url == "http://localhost:8080/v27.0/1/feed"
    assert following.params == {"limit": "2", "until": "1619389766", "__paging_token": "enc_AdAamX"}
    assert following.headers["Accept-Language"] == "en_GB"
    assert following.headers["Authorization"] == "Bearer the-token"


def nested_comments(post_id: str, token: str, proof: str) -> dict[str, Any]:
    """What ``comments.summary(true)`` adds to a post: a list of its own, with a link."""
    link = (
        f"{GRAPH}/{post_id}/comments?access_token={token}&pretty=0&summary=true"
        f"&appsecret_proof={proof}&limit=25&after=MjUZD"
    )
    return {
        "data": [{"id": f"{post_id}_9", "message": "hi"}],
        "paging": {"cursors": {"before": "MQZDZD", "after": "MjUZD"}, "next": link},
        "summary": {"total_count": 40},
    }


def test_paging_links_inside_items_lose_the_token():
    # The proof of "the-token" with "the-secret", as in test_an_app_secret_adds_its_proof.
    proof = "f5b09c8acdb18571cae3e66edf0f48355330da5a725eb5361f27207a386398f0"
    posts = {"data": [{"id": "1_1", "comments": nested_comments("1_1", "the-token", proof)}]}
    one = {"id": "1", "posts": {"data": [{"id": "1_2"}], "paging": {"next": f"{GRAPH}/1/posts"}}}
    one["posts"]["paging"]["previous"] = f"{GRAPH}/1/posts?access_token=the-token&before=x#top"
    one["posts"]["data"][0]["comments"] = nested_comments("1_2", "the-token", proof)
    client, _ = offline(
        json_response(posts),
        json_response(one),
        json_response({"data": [one]}),
        app_secret="the-secret",
    )
    found = [
        *client.page("1").posts(fields=["id", "comments.summary(true)"]).collect(),
        *client.page("1", fields="posts{comments.summary(true)}").collect(),
        *client.paginate("me/accounts").collect(),
    ]
    text = json.dumps(found)
    assert "the-token" not in text
    assert proof not in text
    assert found[0]["comments"]["paging"]["next"] == (
        f"{GRAPH}/1_1/comments?pretty=0&summary=true&limit=25&after=MjUZD"
    )
    assert found[0]["comments"]["summary"] == {"total_count": 40}
    assert found[1]["posts"]["paging"] == {
        "next": f"{GRAPH}/1/posts",
        "previous": f"{GRAPH}/1/posts?before=x#top",
    }


def test_fetch_leaves_the_token_out_of_paging_links():
    link = f"{GRAPH}/1/posts?access_token=the-token&limit=2&after=QVFIUmx"
    body = {
        "data": [{"id": "1_1", "comments": nested_comments("1_1", "the-token", "proof")}],
        "paging": {"cursors": {"after": "QVFIUmx"}, "next": link},
    }
    client, _ = offline(json_response(body), json_response(body))
    answers = [client.fetch("1/posts"), asyncio.run(client.afetch("1/posts"))]
    for answer in answers:
        assert "the-token" not in json.dumps(answer)
        assert answer["paging"]["next"] == f"{GRAPH}/1/posts?limit=2&after=QVFIUmx"
        assert answer["data"][0]["comments"]["data"] == [{"id": "1_1_9", "message": "hi"}]


def test_an_empty_page_with_a_link_is_not_the_end():
    # Items are filtered for privacy after the page is cut, so a page can be empty.
    more = {"cursors": {"after": "abc"}, "next": f"{GRAPH}/1_1/comments?after=abc"}
    client, transport = offline(
        json_response({"data": [], "paging": more}),
        json_response({"data": [{"id": "1_1_9"}]}),
    )
    assert client.post("1_1").comments().collect() == [{"id": "1_1_9"}]
    assert transport.requests[1].params["after"] == "abc"


def test_the_cursor_limit_ends_a_list_without_failing(caplog):
    more = {"cursors": {"after": "abc"}, "next": f"{GRAPH}/1_1/comments?after=abc"}
    client, transport = offline(
        json_response({"data": [{"id": "1_1"}, {"id": "1_2"}]}),
        json_response({"data": [{"id": "1_1_1"}], "paging": more}),
        json_response(TOO_DEEP, 400),
        json_response({"data": [{"id": "1_2_1"}]}),
    )
    with caplog.at_level(logging.WARNING, logger="socialreaper"):
        iterator = iter(client.page("1").posts().comments())
        comments = list(iterator)
    assert [comment["id"] for comment in comments] == ["1_1_1", "1_2_1"]
    (message,) = caplog.messages
    assert "pages no further" in message
    assert message.endswith("[GET 1_1/comments?limit=100&after=abc]")
    assert iterator.ended == "cap"
    assert len(transport.requests) == 4

    # Any list read with paginate() ends there too.
    caplog.clear()
    client, transport = offline(
        json_response({"data": [{"id": "1_1_1"}], "paging": more}),
        json_response(TOO_DEEP, 400),
    )
    with caplog.at_level(logging.WARNING, logger="socialreaper"):
        comments = client.paginate("1_1/comments").collect()
    assert [comment["id"] for comment in comments] == ["1_1_1"]
    assert "pages no further" in caplog.text
    assert transport.requests[1].params["after"] == "abc"

    # Asked for directly, the same answer is an ordinary error.
    client, _ = offline(json_response(TOO_DEEP, 400))
    with pytest.raises(BadRequestError, match="After Cursor"):
        client.fetch("1_1/comments", params={"after": "abc"})


def test_a_list_stopped_by_its_limit_continues_when_the_limit_is_raised(tmp_path):
    def answer(request):
        start = int(request.params.get("after", 0))
        end = start + int(request.params["limit"])
        body: dict[str, Any] = {"data": [{"id": f"p{n}"} for n in range(start, end)]}
        body["paging"] = {"cursors": {"after": str(end)}, "next": f"{GRAPH}/pages/search"}
        return json_response(body)

    transport = MockTransport(answer)
    client = Facebook("the-token", transport=transport)
    instant(client)
    progress = tmp_path / "pages.json"

    def run(limit: int) -> list[str]:
        query = client.search_pages("news", limit=limit)
        return [page["id"] for page in query.resumable(progress)]

    assert run(2) == ["p0", "p1"]
    transport.requests.clear()
    assert run(4) == ["p2", "p3"]
    assert [request.params["after"] for request in transport.requests] == ["2"]
    transport.requests.clear()
    assert run(4) == []
    assert transport.requests == []


def test_insights_do_not_follow_their_links():
    # Each insights answer links to the stretch of time after it, without end.
    link = (
        f"{GRAPH}/1/insights?access_token=x&metric=page_follows&since=1583910000&until=1584082800"
    )
    metric = {
        "name": "page_follows",
        "period": "day",
        "values": [],
        "id": "1/insights/page_follows/day",
    }
    answer = json_response({"data": [metric], "paging": {"previous": link, "next": link}})
    client, transport = offline(answer, answer, answer, answer)
    since = datetime(2026, 11, 1, tzinfo=UTC)
    assert client.page("1").insights(
        "page_follows", since=since, until=date(2026, 11, 4)
    ).collect() == [metric]
    assert client.node("1").edge("insights", params={"metric": "page_follows"}).collect() == [
        metric
    ]
    assert client.paginate("1/insights/page_follows").collect() == [metric]
    assert client.post("1_1").insights(metrics=["post_media_view"]).collect() == [metric]
    assert len(transport.requests) == 4
    assert transport.requests[3].params == {"metric": "post_media_view"}
    assert transport.requests[0].params == {
        "metric": "page_follows",
        "since": "1793491200",
        "until": "1793750400",
    }


def test_the_page_size_follows_the_limit():
    client, transport = offline(*[json_response({"data": []}) for _ in range(4)])
    client.page("1").posts(limit=3).collect()
    client.page("1").posts(limit=250).collect()
    client.page("1").posts().collect()
    client.page_size = 25
    client.post("1_1").comments().collect()
    assert [request.params["limit"] for request in transport.requests] == ["3", "100", "100", "25"]


def test_friendly_parameters_and_extra_ones():
    client, transport = offline(*[json_response({"data": []}) for _ in range(5)])
    client.page("1").posts(
        since="2026-01-31", until=1798761600, params={"include_hidden": True}
    ).collect()
    client.page("1").photos().collect()
    client.page("1").videos(type="tagged").collect()
    client.post("1_1").comments(order="desc", filter="stream").collect()
    client.post("1_1").reactions(type="LOVE", params={"summary": "total_count"}).collect()
    paths = [request.url.removeprefix(GRAPH + "/") for request in transport.requests]
    assert paths == ["1/posts", "1/photos", "1/videos", "1_1/comments", "1_1/reactions"]
    params = [{k: v for k, v in r.params.items() if k != "limit"} for r in transport.requests]
    assert params == [
        {"since": "2026-01-31", "until": "1798761600", "include_hidden": "true"},
        {"type": "uploaded"},
        {"type": "tagged"},
        {"order": "reverse_chronological", "filter": "stream"},
        {"type": "LOVE", "summary": "total_count"},
    ]


def test_times_for_lists_without_a_date_filter_are_sent_in_seconds():
    client, transport = offline(*[json_response({"data": []}) for _ in range(4)])
    page = client.page("1")
    east = timezone(timedelta(hours=10))
    page.edge(
        "ratings", params={"since": datetime(2026, 1, 1, 10, tzinfo=east), "until": "yesterday"}
    ).collect()
    page.tagged(params={"since": datetime(2026, 1, 1)}).collect()
    page.photos(params={"until": date(2026, 1, 1)}).collect()
    page.videos(params={"since": 1767225600.5, "until": None}).collect()
    sent = [
        {k: v for k, v in request.params.items() if k in ("since", "until")}
        for request in transport.requests
    ]
    assert sent == [
        {"since": "1767225600", "until": "yesterday"},
        {"since": "1767225600"},
        {"until": "1767225600"},
        {"since": "1767225600"},
    ]
    with pytest.raises(ConfigurationError, match="a date is empty"):
        page.edge("ratings", params={"since": ""})


def test_comments_come_in_the_order_asked_for():
    given = (None, "asc", "desc", "chronological", "reverse_chronological")
    comments = json_response({"data": [{"id": "1_1_1"}]})
    client, transport = offline(comments, *[json_response({"data": []}) for _ in given])
    post = client.post("1_1")
    post.comments(order="asc").replies(order="desc").collect()
    for order in given[:-1]:
        post.comments(order=order).collect()
    assert [request.params.get("order") for request in transport.requests] == [
        "chronological",
        "reverse_chronological",
        None,
        "chronological",
        "reverse_chronological",
        "chronological",
    ]
    for order in ("newest", "ASC", True):
        with pytest.raises(ConfigurationError, match='order must be "asc" or "desc"'):
            post.comments(order=order)


def test_my_pages_asks_for_no_tokens_unless_told_to():
    client, transport = offline(json_response({"data": []}), json_response({"data": []}))
    client.my_pages().collect()
    client.my_pages(fields=["id", "access_token"]).collect()
    assert transport.requests[0].url == f"{GRAPH}/me/accounts"
    assert transport.requests[0].params["fields"] == "id,name,category,category_list,tasks"
    assert transport.requests[1].params["fields"] == "id,access_token"


def test_comments_without_an_id_have_no_replies():
    # What an app with Page Public Content Access gets: no comment ids.
    client, transport = offline(
        json_response({"data": [{"created_time": "2026-12-01T10:00:00+0000", "message": "Hi"}]})
    )
    assert client.post("1_1").comments().replies().collect() == []
    assert len(transport.requests) == 1


def test_the_place_among_replies_waits_while_a_comment_without_an_id_comes_first():
    more = {"cursors": {"after": "abc"}, "next": f"{GRAPH}/1_1_1/comments?after=abc"}
    client, _ = offline(
        json_response({"data": [{"id": "1_1_1"}]}),
        json_response({"data": [{"id": "r1"}, {"id": "r2"}], "paging": more}),
    )
    iterator = iter(client.post("1_1").comments().replies())
    assert next(iterator) == {"id": "r1"}
    saved = iterator.checkpoint
    comments = [{"message": "Hi"}, {"id": "1_1_1"}]
    client, transport = offline(
        json_response({"data": comments}), json_response({"data": [{"id": "r1"}, {"id": "r2"}]})
    )
    replies = client.post("1_1").comments().replies().resume(saved).collect()
    assert replies == [{"id": "r2"}]
    assert len(transport.requests) == 2


def test_pictures_are_asked_for_as_json():
    data = {"height": 50, "is_silhouette": False, "url": "https://scontent.example/p.jpg"}
    client, transport = offline(json_response({"data": data}), json_response({"data": data}))
    assert client.fetch("facebook/picture") == {"data": data}
    assert client.fetch("facebook/picture", params={"redirect": "false", "type": "large"})
    assert transport.requests[0].params == {"redirect": "false"}
    assert transport.requests[1].params == {"redirect": "false", "type": "large"}


def test_as_page_needs_the_api_to_return_a_token():
    client, _ = offline(json_response({"id": "1"}))
    with pytest.raises(ForbiddenError, match="no token for this Page"):
        client.as_page("1")

    client, transport = offline(
        json_response({"access_token": "the-page-token", "id": "1"}), json_response({"id": "1"})
    )
    page_client = client.as_page("1")
    page_client.me().collect()
    assert transport.requests[0].params == {"fields": "access_token"}
    assert transport.requests[1].headers["Authorization"] == "Bearer the-page-token"


def test_ids_are_quoted_in_paths():
    client, transport = offline(*[json_response({"data": [], "id": "1"}) for _ in range(4)])
    typed = "a b/c?d=1#e"
    client.page(typed).collect()
    client.page(typed).posts().collect()
    client.post(typed).insights("post_media_view").collect()
    with pytest.raises(ForbiddenError):
        client.as_page(typed)
    paths = [request.url.removeprefix(GRAPH + "/") for request in transport.requests]
    quoted = "a%20b%2Fc%3Fd%3D1%23e"
    assert paths == [quoted, f"{quoted}/posts", f"{quoted}/insights", quoted]


def test_an_edge_can_have_a_path_and_parameters_of_its_own():
    client, transport = offline(*[json_response({"data": []}) for _ in range(2)])
    client.page("1").edge("insights/page_follows").collect()
    client.page("1").edge("photos?type=tagged").collect()
    insights, photos = transport.requests
    assert insights.url == f"{GRAPH}/1/insights/page_follows"
    assert photos.url == f"{GRAPH}/1/photos"
    assert photos.params["type"] == "tagged"
    with pytest.raises(ConfigurationError, match="is not an id or a name"):
        client.page("1").edge("../2/posts")


def test_query_types():
    client = Facebook("the-token")
    page = client.page("1")
    assert isinstance(page, Pages)
    assert isinstance(client.my_pages(), Pages)
    assert isinstance(client.search_pages("a"), Pages)
    assert isinstance(page.posts(), Posts)
    assert isinstance(page.feed(), Posts)
    assert isinstance(page.tagged(), Posts)
    assert isinstance(page.photos(), Photos)
    assert isinstance(page.albums(), Albums)
    assert isinstance(page.albums().photos(), Photos)
    assert isinstance(page.videos(), Videos)
    assert isinstance(page.posts().comments(), Comments)
    assert isinstance(page.posts().comments().replies(), Comments)
    assert isinstance(page.photos().comments(), Comments)
    assert isinstance(page.videos().comments(), Comments)
    assert isinstance(page.albums().comments(), Comments)
    assert isinstance(client.post("1_1"), Posts)
    assert isinstance(client.comment("1_1_1"), Comments)
    assert isinstance(client.photo("2"), Photos)
    assert isinstance(client.video("3"), Videos)
    assert isinstance(client.album("4"), Albums)
    for generic in (client.me(), client.node("1"), page.edge("locations"), page.insights("x")):
        assert type(generic) is Nodes
    assert type(page.posts().reactions()) is Nodes
    assert type(page.posts().insights("x")) is Nodes
