"""YouTube.

The first half replays recordings, mostly of BBC News's channel and videos.
They stay on the machine that made them (``pytest --record -k youtube``), and
these tests are skipped where there are none. Commenters, and the channels and
videos of anyone else that come back in search results and the popular chart,
are replaced with stand-ins by ``ANONYMISE`` before a recording is saved.

The second half uses hand-written responses for errors and quirks that cannot
be recorded on demand; the error bodies there marked as captured are copied
from the real API.
"""

from __future__ import annotations

import itertools

import pytest

from socialreaper import (
    AuthenticationError,
    BadRequestError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    Query,
    QuotaExceededError,
    Request,
)
from socialreaper.platforms.youtube import (
    Channels,
    CommentsDisabledError,
    CommentThreads,
    Playlists,
    ResourceNotFoundError,
    SearchResults,
    Videos,
    YouTube,
    _Replies,
)
from socialreaper.query import Limited
from socialreaper.testing import (
    MockTransport,
    instant,
    json_response,
)

from .anonymiser import Anonymiser, Rule

BBC_NEWS = "UC16niRr50-MSBwiO3YDb3RA"
VIDEO = "9im1sjtgKQg"  # "How pregnancy reshapes your brain | BBC News"
OTHER_VIDEO = "NTrQTPjeBsE"  # "What happens when a village loses all of its pubs? | BBC News"
#: A BBC News video whose most relevant threads have more than five replies.
BUSY_VIDEO = "XffqnCQMxnk"  # "Are we still Earth's most intelligent beings? | BBC News"
#: A BBC News video with comments turned off.
COMMENTS_OFF = "r9h0kmV8mVQ"
MISSING_VIDEO = "AAAAAAAAAAA"
#: Official Google channels, which come up in the search for "google io keynote".
GOOGLE, GOOGLE_DEVELOPERS = "UCK8sQmJBp8GCxrOtXWBpyEA", "UC_x5XG1OV2P6uZZ5FSM9Ttw"

THUMBNAILS = [
    f"snippet.thumbnails.{size}.url"
    for size in ("default", "medium", "high", "standard", "maxres", "fhd", "qhd", "uhd")
]

ANONYMISE = Anonymiser(
    # A comment, on its own or inside a thread. A thread's id is its top-level
    # comment's id, so swapping that covers the thread and its replies' parentId.
    Rule(
        lambda item: item.get("kind") == "youtube#comment",
        owner="snippet.authorChannelId.value",
        ids=["id", "snippet.authorChannelId.value"],
        # Display names are @handles, which may contain dots: replace them whole.
        names=["snippet.authorDisplayName"],
        text=["snippet.textDisplay", "snippet.textOriginal"],
        urls=["snippet.authorProfileImageUrl", "snippet.authorChannelUrl", "snippet.imageUrl"],
    ),
    Rule(
        lambda item: item.get("kind") == "youtube#channel",
        ids=["id"],
        names=["snippet.title", "snippet.localized.title"],
        text=["snippet.description", "snippet.localized.description"],
        urls=THUMBNAILS,
        clear=["snippet.customUrl", "brandingSettings"],
    ),
    *(
        Rule(
            lambda item, kind=kind: item.get("kind") == kind,
            owner="snippet.channelId",
            ids=["id", "snippet.channelId"],
            names=["snippet.channelTitle"],
            text=[
                "snippet.title",
                "snippet.description",
                "snippet.localized.title",
                "snippet.localized.description",
            ],
            urls=THUMBNAILS,
            clear=["snippet.tags"],
        )
        for kind in ("youtube#video", "youtube#playlist")
    ),
    Rule(
        lambda item: item.get("kind") == "youtube#searchResult",
        owner="snippet.channelId",
        ids=["id.videoId", "id.channelId", "id.playlistId", "snippet.channelId"],
        names=["snippet.channelTitle"],
        text=["snippet.title", "snippet.description"],
        urls=THUMBNAILS,
    ),
    # An item of a playlist belongs to whoever uploaded its video, who may not
    # be the playlist's owner. Its id encodes the video's id.
    Rule(
        lambda item: item.get("kind") == "youtube#playlistItem",
        owner="snippet.videoOwnerChannelId",
        ids=[
            "id",
            "contentDetails.videoId",
            "snippet.resourceId.videoId",
            "snippet.videoOwnerChannelId",
        ],
        names=["snippet.videoOwnerChannelTitle"],
        text=["snippet.title", "snippet.description"],
        urls=THUMBNAILS,
    ),
    keep=[BBC_NEWS, GOOGLE, GOOGLE_DEVELOPERS],
)


@pytest.fixture
def youtube(make_client) -> YouTube:
    return make_client(YouTube, anonymise=ANONYMISE, api_key="test-api-key")


def test_channel(youtube, first):
    channel = first(youtube.channel("@BBCNews"))
    assert channel["id"] == BBC_NEWS
    assert {"snippet", "contentDetails", "statistics"} <= channel.keys()
    assert channel["contentDetails"]["relatedPlaylists"]["uploads"]
    by_id = first(youtube.channel(BBC_NEWS, parts="id"))
    assert by_id["id"] == BBC_NEWS
    assert "snippet" not in by_id
    assert first(youtube.channel(username="bbcnews"))["id"] == BBC_NEWS


def test_missing_channel(youtube, first):
    with pytest.raises(NotFoundError):
        first(youtube.channel("@socialreaper-no-such-x9"))


def test_channel_uploads_follow_pages(youtube, collect):
    items = collect(youtube.channel(BBC_NEWS).uploads(limit=5, params={"maxResults": 3}))
    assert len(items) == 5
    assert all(item["snippet"]["channelId"] == BBC_NEWS for item in items)
    assert len({item["contentDetails"]["videoId"] for item in items}) == 5


def test_channel_videos(youtube, collect):
    videos = collect(youtube.channel("@BBCNews").videos(limit=3))
    assert len(videos) == 3
    assert all(video["kind"] == "youtube#video" for video in videos)
    assert all(video["snippet"]["channelId"] == BBC_NEWS for video in videos)
    assert {"viewCount"} <= videos[0]["statistics"].keys()
    assert videos[0]["contentDetails"]["duration"].startswith("P")


def test_channel_videos_chain_to_comments(youtube, collect):
    threads = collect(
        youtube.channel("@BBCNews").videos(limit=2).comments(limit=2).with_parent("video_id")
    )
    assert 0 < len(threads) <= 4
    assert all(thread["snippet"]["videoId"] == thread["video_id"] for thread in threads)
    assert all(thread["snippet"]["channelId"] == BBC_NEWS for thread in threads)


def test_video_and_videos(youtube, first, collect):
    video = first(youtube.video(VIDEO))
    assert video["id"] == VIDEO
    assert video["snippet"]["channelId"] == BBC_NEWS
    assert {"contentDetails", "statistics", "status"} <= video.keys()
    videos = collect(youtube.videos([OTHER_VIDEO, MISSING_VIDEO, VIDEO], parts="id"))
    # Unknown ids are left out and the rest keep the order they were asked in.
    assert [video["id"] for video in videos] == [OTHER_VIDEO, VIDEO]


def test_missing_video(youtube, first):
    with pytest.raises(NotFoundError, match="no such video"):
        first(youtube.video(MISSING_VIDEO))
    assert first(youtube.videos([MISSING_VIDEO])) is None


def test_video_comments_follow_pages(youtube, collect):
    threads = collect(youtube.video(BUSY_VIDEO).comments(limit=5, params={"maxResults": 3}))
    assert len(threads) == 5
    assert len({thread["id"] for thread in threads}) == 5
    assert all(thread["snippet"]["videoId"] == BUSY_VIDEO for thread in threads)
    top = threads[0]["snippet"]["topLevelComment"]["snippet"]
    assert {"textDisplay", "authorDisplayName", "likeCount", "publishedAt"} <= top.keys()
    assert "totalReplyCount" in threads[0]["snippet"]


def test_comment_replies(youtube, collect):
    threads = youtube.video(BUSY_VIDEO).comments(sort="relevance", limit=3)
    replies = collect(threads.replies(limit=6).with_parent("thread_id"))
    assert replies
    assert all(reply["snippet"]["parentId"] == reply["thread_id"] for reply in replies)
    per_thread = [
        sum(1 for reply in replies if reply["thread_id"] == thread)
        for thread in {reply["thread_id"] for reply in replies}
    ]
    assert max(per_thread) <= 6


def test_comment_thread(youtube, first, collect):
    thread = first(youtube.video(BUSY_VIDEO).comments(sort="relevance", limit=1))
    assert thread["snippet"]["totalReplyCount"] > 2
    again = first(youtube.comment_thread(thread["id"]))
    assert again["id"] == thread["id"]
    assert again["snippet"]["topLevelComment"]["id"] == thread["id"]
    replies = collect(youtube.comment_thread(thread["id"]).replies(limit=2))
    assert len(replies) == 2
    assert all(reply["snippet"]["parentId"] == thread["id"] for reply in replies)


def test_comments_turned_off_and_missing_videos_are_skipped(youtube, collect):
    threads = collect(youtube.videos([COMMENTS_OFF, MISSING_VIDEO, VIDEO]).comments(limit=2))
    assert len(threads) == 2
    assert all(thread["snippet"]["videoId"] == VIDEO for thread in threads)


def test_channel_comments(youtube, collect):
    threads = collect(youtube.channel(BBC_NEWS).comments(limit=4, params={"maxResults": 2}))
    assert len(threads) == 4
    assert all(thread["snippet"]["channelId"] == BBC_NEWS for thread in threads)
    assert all("videoId" in thread["snippet"] for thread in threads)


def test_channel_playlists_and_their_videos(youtube, first, collect):
    playlists = collect(youtube.channel(BBC_NEWS).playlists(limit=2))
    assert len(playlists) == 2
    assert all(playlist["snippet"]["channelId"] == BBC_NEWS for playlist in playlists)
    chosen = playlists[0]["id"]
    assert first(youtube.playlist(chosen))["id"] == chosen
    items = collect(youtube.playlist(chosen).items(limit=2))
    assert len(items) <= 2
    assert all(item["snippet"]["playlistId"] == chosen for item in items)
    videos = collect(youtube.playlist(chosen).videos(limit=2))
    assert len(videos) <= 2
    assert all(video["kind"] == "youtube#video" for video in videos)


def test_popular(youtube, collect):
    videos = collect(youtube.popular(region_code="US", limit=3))
    assert len(videos) == 3
    assert all(video["kind"] == "youtube#video" for video in videos)
    assert all("viewCount" in video["statistics"] for video in videos)


def test_search_follows_pages(youtube, collect):
    results = collect(
        youtube.search("google io keynote", limit=5, region_code="US", params={"maxResults": 3})
    )
    assert len(results) == 5
    assert all(result["id"]["kind"] == "youtube#video" for result in results)
    assert len({result["id"]["videoId"] for result in results}) == 5
    assert {"title", "channelId", "publishedAt"} <= results[0]["snippet"].keys()


def test_channel_search(youtube, collect):
    results = collect(youtube.channel(BBC_NEWS).search(limit=3, params={"regionCode": "US"}))
    assert len(results) == 3
    assert all(result["snippet"]["channelId"] == BBC_NEWS for result in results)
    published = [result["snippet"]["publishedAt"] for result in results]
    assert published == sorted(published, reverse=True)


def test_search_results_become_videos(youtube, collect):
    videos = collect(youtube.search("google io keynote", limit=3, region_code="US").videos())
    assert len(videos) == 3
    assert all(video["kind"] == "youtube#video" for video in videos)
    assert all("statistics" in video and "contentDetails" in video for video in videos)


def test_fetch_reaches_any_endpoint(youtube, fetch):
    body = fetch(youtube, "videos:batchGetStats", params={"part": "statistics", "id": VIDEO})
    (item,) = body["items"]
    assert item["id"] == VIDEO
    assert "viewCount" in item["statistics"]


def test_paginate_any_list_endpoint(youtube, collect):
    params = {"part": "id", "channelId": BBC_NEWS, "maxResults": 2}
    playlists = collect(youtube.paginate("playlists", params=params, limit=3))
    assert len(playlists) == 3
    assert len({playlist["id"] for playlist in playlists}) == 3


def test_resume_part_way_through(youtube):
    query = youtube.channel(BBC_NEWS).uploads(limit=4, params={"maxResults": 2})
    everything = [item["id"] for item in query]
    assert len(everything) == 4
    iterator = iter(query)
    taken = [next(iterator)["id"] for _ in range(3)]
    rest = [item["id"] for item in query.resume(iterator.checkpoint)]
    assert taken + rest == everything


# -- hand-written responses ----------------------------------------------------

# Captured from the real API on 2026-12-16.
BAD_KEY = {
    "error": {
        "code": 400,
        "message": "API key not valid. Please pass a valid API key.",
        "errors": [
            {
                "message": "API key not valid. Please pass a valid API key.",
                "domain": "global",
                "reason": "badRequest",
            }
        ],
        "status": "INVALID_ARGUMENT",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "API_KEY_INVALID",
                "domain": "googleapis.com",
                "metadata": {"service": "youtube.googleapis.com"},
            },
            {
                "@type": "type.googleapis.com/google.rpc.LocalizedMessage",
                "locale": "en-US",
                "message": "API key not valid. Please pass a valid API key.",
            },
        ],
    }
}
NO_KEY = {
    "error": {
        "code": 403,
        "message": "Permission denied on the service.",
        "errors": [
            {
                "message": "Permission denied on the service.",
                "domain": "global",
                "reason": "forbidden",
            }
        ],
        "status": "PERMISSION_DENIED",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "ACCESS_DENIED",
                "domain": "googleapis.com",
                "metadata": {"service": "youtube.googleapis.com"},
            }
        ],
    }
}
QUOTA = {
    "error": {
        "code": 403,
        "message": (
            "The request cannot be completed because you have exceeded your "
            '<a href="/youtube/data/getting-started#quota">quota</a>.'
        ),
        "errors": [
            {
                "message": (
                    "The request cannot be completed because you have exceeded your "
                    '<a href="/youtube/data/getting-started#quota">quota</a>.'
                ),
                "domain": "youtube.quota",
                "reason": "quotaExceeded",
            }
        ],
    }
}
UNKNOWN_PART = {
    "error": {
        "code": 400,
        "message": "'bogus'",
        "errors": [
            {
                "message": "'bogus'",
                "domain": "youtube.part",
                "reason": "unknownPart",
                "location": "part",
                "locationType": "parameter",
            }
        ],
    }
}
REFUSED = {
    "error": {
        "code": 403,
        "message": "Access forbidden. The request may not be properly authorized.",
        "errors": [
            {
                "message": "Access forbidden. The request may not be properly authorized.",
                "domain": "youtube.common",
                "reason": "forbidden",
            }
        ],
    }
}


def youtube_error(status: int, reason: str, message: str, domain: str, location: str | None = None):
    """An error in YouTube's own layout, which repeats the message in ``errors[0]``."""
    error = {"message": message, "domain": domain, "reason": reason}
    if location:
        error |= {"location": location, "locationType": "parameter"}
    body = {"error": {"code": status, "message": message, "errors": [error]}}
    return json_response(body, status)


def parameter(name: str, anchor: str) -> str:
    """A parameter name as YouTube's error messages link it to the reference."""
    link = f"/youtube/data/reference/rest/v3/commentThreads/list#body.QUERY_PARAMETERS.{anchor}"
    return f'<code><a href="{link}">{name}</a></code>'


# Captured from the real API on 2026-12-17. The API gives this same answer for
# allThreadsRelatedToChannelId with a channel id that does not exist.
def comments_disabled():
    message = (
        f"The video, post, or channel identified by the {parameter('videoId', 'video_id')}, "
        f"{parameter('postId', 'post_id')}, or "
        f"{parameter('allThreadsRelatedToChannelId', 'all_threads_related_to_channel_id')} "
        "parameter has disabled comments, or the request combines "
        f"{parameter('id', 'id')} and {parameter('searchTerms', 'search_terms')}."
    )
    return youtube_error(403, "commentsDisabled", message, "youtube.commentThread", "videoId")


# Captured from the real API on 2026-12-17.
def video_not_found():
    message = (
        f"The video identified by the {parameter('videoId', 'video_id')} "
        "parameter could not be found."
    )
    return youtube_error(404, "videoNotFound", message, "youtube.commentThread", "videoId")


# Captured from the real API on 2026-12-17.
def playlist_not_found():
    message = (
        "The playlist identified with the request's <code>playlistId</code> parameter "
        "cannot be found."
    )
    return youtube_error(404, "playlistNotFound", message, "youtube.playlistItem", "playlistId")


def offline(*responses, **options) -> tuple[YouTube, MockTransport]:
    transport = MockTransport(list(responses))
    client = YouTube("the-api-key", transport=transport, **options)
    instant(client)
    return client, transport


def sleeps(client: YouTube) -> list[float]:
    return client._sleep.__self__.sleeps


def listing(*ids: str, token: str | None = None) -> dict:
    body: dict = {"kind": "youtube#listResponse", "items": [{"id": found} for found in ids]}
    if token:
        body["nextPageToken"] = token
    return body


def test_the_key_travels_in_a_header():
    client, transport = offline(json_response(listing("v1")))
    client.video("v1").collect()
    (request,) = transport.requests
    assert request.url == "https://www.googleapis.com/youtube/v3/videos"
    assert request.headers["X-Goog-Api-Key"] == "the-api-key"
    assert request.params == {
        "part": "snippet,contentDetails,statistics,status,topicDetails",
        "id": "v1",
    }
    assert "the-api-key" not in request.describe()


def test_arguments_are_checked_before_any_request():
    with pytest.raises(ConfigurationError, match="api_key"):
        YouTube("")
    client, transport = offline()
    with pytest.raises(ConfigurationError):
        client.channel()
    with pytest.raises(ConfigurationError):
        client.channel("@a", username="b")
    with pytest.raises(ConfigurationError, match="does not name one channel"):
        client.channel("https://www.youtube.com/c/SomeName")
    with pytest.raises(ConfigurationError, match="does not name one video"):
        client.video("https://www.youtube.com/feed/trending")
    with pytest.raises(ConfigurationError, match="relevance"):
        client.video("v1").comments(sort="relevance", search_terms="x")
    with pytest.raises(ConfigurationError, match="relevance"):
        client.video("v1").comments(params={"order": "relevance", "searchTerms": "x"})
    assert transport.requests == []


@pytest.mark.parametrize(
    ("reference", "selector"),
    [
        (BBC_NEWS, {"id": BBC_NEWS}),
        ("@BBCNews", {"forHandle": "@BBCNews"}),
        ("BBCNews", {"forHandle": "@BBCNews"}),
        (f"https://www.youtube.com/channel/{BBC_NEWS}/videos", {"id": BBC_NEWS}),
        ("youtube.com/@BBCNews", {"forHandle": "@BBCNews"}),
        ("https://www.youtube.com/user/bbcnews", {"forUsername": "bbcnews"}),
    ],
)
def test_channel_references(reference, selector):
    client, transport = offline(json_response(listing("UCx")))
    client.channel(reference).collect()
    params = dict(transport.requests[0].params)
    assert params.pop("part") == "snippet,contentDetails,statistics"
    assert params == selector


@pytest.mark.parametrize(
    "reference",
    [
        VIDEO,
        f"https://www.youtube.com/watch?v={VIDEO}&t=10s",
        f"https://youtu.be/{VIDEO}?si=abc",
        f"https://www.youtube.com/shorts/{VIDEO}",
        f"youtube.com/live/{VIDEO}",
    ],
)
def test_video_references(reference):
    client, transport = offline(json_response(listing(VIDEO)))
    client.video(reference).collect()
    assert transport.requests[0].params["id"] == VIDEO


def test_a_playlist_url():
    client, transport = offline(json_response(listing("i1")))
    client.playlist("https://www.youtube.com/playlist?list=PLabc").items(limit=1).collect()
    assert transport.requests[0].params["playlistId"] == "PLabc"


def test_a_bad_key_is_an_authentication_error():
    client, transport = offline(json_response(BAD_KEY, 400))
    with pytest.raises(AuthenticationError, match="API key not valid") as caught:
        client.video("v1").collect()
    assert caught.value.code == "API_KEY_INVALID"
    assert len(transport.requests) == 1

    client, _ = offline(json_response(NO_KEY, 403))
    with pytest.raises(AuthenticationError, match="Permission denied") as caught:
        client.video("v1").collect()
    assert caught.value.code == "ACCESS_DENIED"


def test_an_empty_quota_as_the_api_reports_it():
    client, _ = offline(json_response(QUOTA, 403))
    with pytest.raises(QuotaExceededError, match="exceeded your quota") as caught:
        client.video("v1").collect()
    error = caught.value
    assert (error.status, error.code) == (403, "quotaExceeded")
    assert "<" not in error.message
    # The fake clock starts at 05:46:40 Pacific; quotas reset at midnight there.
    assert error.retry_after == 18 * 3600 + 13 * 60 + 20
    assert sleeps(client) == []


def test_throttling_stays_throttling_whatever_the_details_say():
    # Google's front end can add a reason of its own in details. Where it is
    # one the client does not know, the one in errors decides.
    throttled = {
        "error": {
            "code": 403,
            "message": "Quota exceeded for quota metric 'Queries' and limit 'Queries per minute'",
            "errors": [{"message": "...", "domain": "usageLimits", "reason": "rateLimitExceeded"}],
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                    "reason": "RATE_LIMIT_EXCEEDED",
                    "domain": "googleapis.com",
                }
            ],
        }
    }
    client, transport = offline(json_response(throttled, 403), json_response(listing("v1")))
    assert [video["id"] for video in client.video("v1")] == ["v1"]
    assert len(transport.requests) == 2
    assert len(sleeps(client)) == 1


def test_an_empty_quota_stops_a_chain_and_is_not_retried():
    client, transport = offline(json_response(QUOTA, 403))
    with pytest.raises(QuotaExceededError):
        client.videos(["a", "b", "c"]).comments().collect()
    assert len(transport.requests) == 1
    assert sleeps(client) == []


def test_a_bad_parameter():
    client, _ = offline(json_response(UNKNOWN_PART, 400))
    with pytest.raises(BadRequestError, match="bogus") as caught:
        client.video("v1", parts="bogus").collect()
    assert (caught.value.status, caught.value.code) == (400, "unknownPart")


def test_a_refusal_is_forbidden():
    client, _ = offline(json_response(REFUSED, 403))
    with pytest.raises(ForbiddenError) as caught:
        client.fetch("videos", params={"part": "id", "id": "v1", "onBehalfOfContentOwner": "x"})
    assert caught.value.code == "forbidden"
    assert not isinstance(caught.value, CommentsDisabledError)


def test_what_is_skipped_has_its_own_error_classes():
    client, _ = offline(comments_disabled(), video_not_found())
    with pytest.raises(CommentsDisabledError) as disabled:
        client.fetch("commentThreads", params={"part": "id", "videoId": "off"})
    assert isinstance(disabled.value, ForbiddenError)
    assert disabled.value.code == "commentsDisabled"
    assert "<" not in disabled.value.message
    with pytest.raises(ResourceNotFoundError) as missing:
        client.fetch("commentThreads", params={"part": "id", "videoId": "gone"})
    assert isinstance(missing.value, NotFoundError)
    assert missing.value.code == "videoNotFound"
    assert "videoId parameter could not be found" in missing.value.message


def test_a_named_playlist_that_does_not_exist_is_an_error():
    client, _ = offline(playlist_not_found())
    with pytest.raises(ResourceNotFoundError):
        client.playlist("PLmissing").items().collect()


def test_throttling_backs_off_and_tries_again():
    # Not captured: the status and reason are from the errors reference.
    throttled = youtube_error(
        403, "rateLimitExceeded", "The request rate limit has been exceeded.", "youtube.common"
    )
    client, transport = offline(throttled, json_response(listing("v1")))
    assert client.video("v1").collect() == [{"id": "v1"}]
    assert len(transport.requests) == 2
    assert sleeps(client) == [5.0]


def test_search_and_batch_stats_have_buckets_of_their_own():
    client, _ = offline()
    assert client._bucket(Request.get("search")) == "search"
    assert client._bucket(Request.get("videos:batchGetStats")) == "stats"
    assert client._bucket(Request.get("https://www.googleapis.com/youtube/v3/search")) == "search"
    assert client._bucket(Request.get("videos")) == "main"
    assert client._bucket(Request.get("commentThreads")) == "main"


def test_pages_follow_the_token_and_the_limit_sets_the_page_size():
    client, transport = offline(
        json_response(listing("t1", "t2", token="PAGE2")), json_response(listing("t3"))
    )
    assert [thread["id"] for thread in client.video("v1").comments()] == ["t1", "t2", "t3"]
    first_request, second_request = transport.requests
    assert first_request.params == {
        "part": "id,snippet,replies",
        "videoId": "v1",
        "order": "time",
        "maxResults": "100",
    }
    assert second_request.params == {**first_request.params, "pageToken": "PAGE2"}

    client, transport = offline(json_response(listing("t1", "t2", "t3", token="PAGE2")))
    assert len(client.video("v1").comments(limit=3).collect()) == 3
    (request,) = transport.requests
    assert request.params["maxResults"] == "3"


def test_the_page_size_follows_the_client():
    client, transport = offline(*[json_response(listing()) for _ in range(5)], page_size=20)
    client.video("v1").comments().collect()
    client.video("v1").comments(limit=3).collect()
    client.search("cats").collect()
    client.page_size = 80
    client.video("v1").comments().collect()
    client.search("cats").collect()
    sizes = [request.params["maxResults"] for request in transport.requests]
    assert sizes == ["20", "3", "20", "80", "50"]


def test_a_list_without_items_is_empty():
    nothing = {"kind": "youtube#channelListResponse", "pageInfo": {"totalResults": 0}}
    client, _ = offline(json_response(nothing))
    assert client.paginate("channels", params={"part": "id", "forHandle": "@x"}).collect() == []
    client, _ = offline(json_response(nothing))
    with pytest.raises(NotFoundError, match="no such channel"):
        client.channel("@x").collect()


def test_several_channels_are_asked_for_by_id_in_one_request_and_by_name_in_one_each():
    ids = [f"UC{number:022}" for number in range(60)]
    client, transport = offline(
        json_response(listing(*reversed(ids[:50]))),
        json_response(listing(*ids[51:])),
        json_response(listing("UCb")),
        json_response(listing()),
        json_response(listing("UCc")),
        json_response(listing("UCd")),
    )
    query = client.channels(
        ["@b", *ids, "youtube.com/@Gone", f"https://www.youtube.com/channel/{ids[0]}"],
        usernames="c, d,C",
        parts="id",
    )
    assert [channel["id"] for channel in query] == [*ids[:50], *ids[51:], "UCb", "UCc", "UCd"]
    selectors = [dict(request.params) for request in transport.requests]
    assert {params.pop("part") for params in selectors} == {"id"}
    # Without maxResults, five results a page is what the API documents.
    assert selectors == [
        {"id": ",".join(ids[:50]), "maxResults": "50"},
        {"id": ",".join(ids[50:]), "maxResults": "50"},
        {"forHandle": "@b"},
        {"forHandle": "@Gone"},
        {"forUsername": "c"},
        {"forUsername": "d"},
    ]


def test_lookups_are_split_into_requests_of_50_and_keep_their_order():
    ids = [f"v{number}" for number in range(120)]

    def answer(request: Request):
        asked = request.params["id"].split(",")
        return json_response(listing(*reversed(asked)))

    transport = MockTransport(answer)
    client = YouTube("the-api-key", transport=transport)
    assert [video["id"] for video in client.videos(ids)] == ids
    assert [len(request.params["id"].split(",")) for request in transport.requests] == [50, 50, 20]
    assert all("maxResults" not in request.params for request in transport.requests)


def test_channel_videos_come_from_the_uploads_playlist():
    channel = {"id": "UCx", "contentDetails": {"relatedPlaylists": {"uploads": "UUx"}}}
    items = {
        "items": [
            {"id": "item1", "contentDetails": {"videoId": "a"}},
            {"id": "item2", "snippet": {"resourceId": {"videoId": "b"}}},
        ]
    }
    client, transport = offline(
        json_response({"items": [channel]}), json_response(items), json_response(listing("a", "b"))
    )
    assert [video["id"] for video in client.channel("@x").videos(limit=10)] == ["a", "b"]
    lookup, playlist, videos = transport.requests
    assert lookup.url.endswith("/channels")
    assert lookup.params["forHandle"] == "@x"
    assert playlist.url.endswith("/playlistItems")
    assert playlist.params == {
        "part": "snippet,contentDetails,status",
        "playlistId": "UUx",
        "maxResults": "10",
    }
    assert videos.url.endswith("/videos")
    assert videos.params["id"] == "a,b"

    # Named by id, the channel is asked only for the part that holds the playlist id.
    client, transport = offline(
        json_response({"items": [channel]}), json_response(items), json_response(listing("a", "b"))
    )
    client.channel(BBC_NEWS).videos().collect()
    assert transport.requests[0].params == {"part": "contentDetails", "id": BBC_NEWS}


def test_a_channel_without_uploads_has_no_videos():
    client, transport = offline(json_response({"items": [{"id": "UCx", "contentDetails": {}}]}))
    assert client.channel("@x").videos().collect() == []
    assert len(transport.requests) == 1

    channel = {"id": "UCx", "contentDetails": {"relatedPlaylists": {"uploads": "UUx"}}}
    client, _ = offline(json_response({"items": [channel]}), playlist_not_found())
    assert client.channel("@x").uploads().collect() == []

    # A channel that does not exist is still an error.
    client, _ = offline(json_response({"items": []}))
    with pytest.raises(NotFoundError, match="no such channel"):
        client.channel(BBC_NEWS).videos().collect()


def uploads(videos: list[str]):
    """Answers for a channel whose uploads playlist holds ``videos``, and for their lookups."""
    channel = {"id": "UCx", "contentDetails": {"relatedPlaylists": {"uploads": "UUx"}}}

    def answer(request: Request):
        if request.url.endswith("/channels"):
            return json_response({"items": [channel]})
        if request.url.endswith("/playlistItems"):
            start = int(request.params.get("pageToken") or 0)
            end = start + int(request.params["maxResults"])
            items = [
                {"id": f"item-{video}", "contentDetails": {"videoId": video}}
                for video in videos[start:end]
            ]
            more = {"nextPageToken": str(end)} if end < len(videos) else {}
            return json_response({"items": items, **more})
        return json_response(listing(*request.params["id"].split(",")))

    return answer


@pytest.mark.parametrize("source", ["channel", "playlist"])
def test_videos_resume_when_their_playlist_has_changed(tmp_path, source):
    videos = ["a", "b", "c", "d"]
    client = YouTube("the-api-key", transport=MockTransport(uploads(videos)))
    progress = tmp_path / "progress.json"

    def run(limit: int, take: int | None = None) -> list[str]:
        start = client.channel("@x") if source == "channel" else client.playlist("UUx")
        iterator = iter(start.videos(limit=limit).resumable(progress))
        taken = [video["id"] for video in itertools.islice(iterator, take)]
        iterator.save_checkpoint()
        return taken

    # A higher limit adds videos to the request the first run stopped in.
    assert run(2, take=1) == ["a"]
    assert run(4) == ["b", "c", "d"]

    # A new upload moves every video along the playlist, and a deleted one moves
    # those after it back.
    progress.unlink()
    assert run(4, take=1) == ["a"]
    videos.insert(0, "new")
    videos.remove("a")
    assert run(4) == ["b", "c", "d"]


def upload(video: str, listed: str, published: str | None) -> dict:
    content = {"videoId": video, "videoPublishedAt": published}
    return {
        "id": f"item-{video}",
        "snippet": {"publishedAt": listed},
        "contentDetails": {key: value for key, value in content.items() if value},
    }


@pytest.mark.parametrize("step", ["uploads", "videos"])
def test_a_live_broadcast_before_newer_videos_does_not_end_the_list_at_since(collect, step):
    channel = {"id": "UCx", "contentDetails": {"relatedPlaylists": {"uploads": "UUx"}}}
    items = [
        upload("live-old", "2026-12-20T09:00:00Z", "2026-12-19T00:00:00Z"),
        upload("new", "2026-12-30T00:00:00Z", "2026-12-30T00:00:00Z"),
        upload("live-new", "2026-12-29T09:00:00Z", "2026-12-20T00:00:00Z"),
        upload("new-too", "2026-12-28T00:00:00Z", "2026-12-28T00:00:00Z"),
        upload("old", "2026-12-27T00:00:00Z", "2026-12-27T00:00:00Z"),
        upload("never-reached", "2026-12-30T00:00:00Z", "2026-12-30T00:00:00Z"),
    ]
    wanted = ["new", "live-new", "new-too"]
    client, transport = offline(
        json_response({"items": [channel]}),
        json_response({"items": items, "nextPageToken": "more"}),
        json_response(listing(*wanted)),
    )
    found = collect(getattr(client.channel("@x"), step)(since="2026-12-28"))
    assert [item["id"].removeprefix("item-") for item in found] == wanted
    assert len(transport.requests) == (3 if step == "videos" else 2)

    # A video without a date of its own, such as a private one, is no live broadcast.
    hidden = upload("hidden", "2026-12-20T09:00:00Z", None)
    client, _ = offline(
        json_response({"items": [channel]}), json_response({"items": [hidden, *items]})
    )
    assert collect(client.channel("@x").uploads(since="2026-12-28")) == []


@pytest.mark.parametrize("part", ["snippet", "contentDetails", ["id", "snippet"], "", None])
def test_since_needs_the_parts_that_hold_the_dates(part):
    client, transport = offline()
    with pytest.raises(ConfigurationError, match="since needs the parts"):
        client.channel("@x").uploads(since="2026-12-28", params={"part": part})
    assert transport.requests == []
    client.channel("@x").uploads(params={"part": part})


@pytest.mark.parametrize("part", ["contentDetails,snippet", ["snippet", "contentDetails"]])
def test_since_takes_other_parts_that_hold_the_dates(part):
    channel = {"id": "UCx", "contentDetails": {"relatedPlaylists": {"uploads": "UUx"}}}
    items = [
        upload(day, f"{day}T00:00:00Z", f"{day}T00:00:00Z") for day in ("2026-12-28", "2026-12-27")
    ]
    client, transport = offline(
        json_response({"items": [channel]}), json_response({"items": items})
    )
    found = client.channel("@x").uploads(since="2026-12-28", params={"part": part}).collect()
    assert [item["id"] for item in found] == ["item-2026-12-28"]
    assert transport.requests[1].params["part"] == part


def thread(found: str, total: int, inside: int) -> dict:
    replies = [{"id": f"{found}.r{n}", "snippet": {"parentId": found}} for n in range(inside)]
    body: dict = {"id": found, "snippet": {"totalReplyCount": total}}
    if replies:
        body["replies"] = {"comments": replies}
    return body


def test_replies_use_what_the_thread_already_holds():
    threads = {"items": [thread("t1", 2, 2), thread("t2", 7, 5), thread("t3", 0, 0)]}
    fetched = listing(*[f"t2.r{n}" for n in range(7)])
    client, transport = offline(json_response(threads), json_response(fetched))
    replies = client.video("v1").comments().replies().collect()
    assert [reply["id"] for reply in replies] == ["t1.r0", "t1.r1", *[f"t2.r{n}" for n in range(7)]]
    # Only the thread with more replies than it holds needed a request.
    assert len(transport.requests) == 2
    assert transport.requests[1].url.endswith("/comments")
    assert transport.requests[1].params == {
        "part": "id,snippet",
        "parentId": "t2",
        "maxResults": "100",
    }

    client, transport = offline(json_response(threads))
    limited = client.video("v1").comments().replies(limit=1)
    assert [reply["id"] for reply in limited.limit(1)] == ["t1.r0"]


def test_replies_resume_when_a_thread_gains_or_loses_replies():
    # Between runs a thread can go from holding all its replies to needing the
    # API's pages, or back. The API pages three replies at a time here.
    total = {"replies": 5}

    def answer(request: Request):
        count = total["replies"]
        if request.url.endswith("/commentThreads"):
            return json_response({"items": [thread("t1", count, min(count, 5))]})
        ids = [f"t1.r{n}" for n in range(count)]
        if request.params.get("pageToken"):
            return json_response(listing(*ids[3:]))
        return json_response(listing(*ids[:3], token="PAGE2" if count > 3 else None))

    transport = MockTransport(answer)
    client = YouTube("the-api-key", transport=transport)
    query = client.video("v1").comments().replies()

    def stop_after(taken: int):
        iterator = iter(query)
        ids = [next(iterator)["id"] for _ in range(taken)]
        iterator.close()
        return ids, iterator.checkpoint

    def paths() -> list[str]:
        return [request.url.rsplit("/", 1)[-1] for request in transport.requests]

    # Held replies, then held again: the rest of them, without a request for replies.
    assert stop_after(2) == (
        ["t1.r0", "t1.r1"],
        {
            "parent": None,
            "child": {"inner": {"given": ["t1.r0", "t1.r1"]}, "count": 2},
            "key": "t1",
        },
    )
    transport.requests.clear()
    _, checkpoint = stop_after(2)
    transport.requests.clear()
    assert [reply["id"] for reply in query.resume(checkpoint)] == ["t1.r2", "t1.r3", "t1.r4"]
    assert paths() == ["commentThreads"]

    # Held replies, then a sixth reply: the API's pages, without those given.
    _, checkpoint = stop_after(3)
    total["replies"] = 6
    transport.requests.clear()
    assert [reply["id"] for reply in query.resume(checkpoint)] == ["t1.r3", "t1.r4", "t1.r5"]
    assert paths() == ["commentThreads", "comments", "comments"]

    # The API's pages, then one reply deleted: the page the checkpoint names.
    taken, checkpoint = stop_after(4)
    assert taken == ["t1.r0", "t1.r1", "t1.r2", "t1.r3"]
    assert checkpoint["child"]["inner"]["request"]["params"]["pageToken"] == "PAGE2"
    total["replies"] = 5
    transport.requests.clear()
    assert [reply["id"] for reply in query.resume(checkpoint)] == ["t1.r4"]
    assert paths() == ["commentThreads", "comments"]

    # Every reply deleted: nothing to continue and nothing to ask for.
    total["replies"] = 0
    transport.requests.clear()
    assert query.resume(checkpoint).collect() == []
    assert paths() == ["commentThreads"]


def test_replies_stopped_by_their_limit_continue_when_the_limit_is_raised(tmp_path):
    # replies() follows a thread step, and a thread already finished is not
    # visited again, so the replies step runs here on its own: once with the
    # replies a thread holds, and once with the API's pages.
    replies = [f"t1.r{n}" for n in range(5)]

    def answer(request: Request):
        start = int(request.params.get("pageToken") or 0)
        end = start + int(request.params["maxResults"])
        return json_response(listing(*replies[start:end], token=str(end)))

    transport = MockTransport(answer)
    client = YouTube("the-api-key", transport=transport)
    instant(client)
    request = Request("GET", "comments", {"part": "id,snippet", "parentId": "t1", "maxResults": 2})

    def run(held: tuple[dict, ...] | None, limit: int) -> list[str]:
        node = Limited(_Replies(request, client._page, held=held), limit)
        progress = tmp_path / ("fetched.json" if held is None else "held.json")
        return [reply["id"] for reply in Query(client, node).resumable(progress)]

    held = tuple({"id": reply} for reply in replies)
    assert run(held, 2) == ["t1.r0", "t1.r1"]
    assert run(held, 4) == ["t1.r2", "t1.r3"]
    assert run(held, 4) == []
    assert transport.requests == []

    assert run(None, 2) == ["t1.r0", "t1.r1"]
    assert run(None, 4) == ["t1.r2", "t1.r3"]
    assert [sent.params.get("pageToken") for sent in transport.requests] == [None, "2"]
    transport.requests.clear()
    assert run(None, 4) == []
    assert transport.requests == []


def test_replies_in_another_format_are_fetched():
    threads = {"items": [thread("t1", 2, 2)]}
    client, transport = offline(json_response(threads), json_response(listing("t1.r0", "t1.r1")))
    client.video("v1").comments().replies(text_format="plainText").collect()
    assert transport.requests[1].params["textFormat"] == "plainText"

    # Asked for in the same format as the threads, what they hold will do.
    client, transport = offline(json_response(threads))
    client.video("v1").comments(text_format="plainText").replies(text_format="plainText").collect()
    assert len(transport.requests) == 1
    assert transport.requests[0].params["textFormat"] == "plainText"
    # So will the API's default, html, whether it is named or not.
    for query in (
        lambda video: video.comments().replies(text_format="html"),
        lambda video: video.comments(text_format="html").replies(),
    ):
        client, transport = offline(json_response(threads))
        assert len(query(client.video("v1")).collect()) == 2
        assert len(transport.requests) == 1

    # A thread named by id is asked for its replies directly.
    client, transport = offline(json_response(listing("t9.r0")))
    client.comment_thread("t9", text_format="plainText").replies().collect()
    assert transport.requests[0].params == {
        "part": "id,snippet",
        "parentId": "t9",
        "textFormat": "plainText",
        "maxResults": "100",
    }


def test_search_results_lead_on_by_their_video_ids():
    results = {
        "items": [
            {"id": {"kind": "youtube#video", "videoId": "v1"}},
            {"id": {"kind": "youtube#channel", "channelId": "UCx"}},
            {"id": {"kind": "youtube#video", "videoId": "v2"}},
        ]
    }
    client, transport = offline(json_response(results), json_response(listing("v1", "v2")))
    assert [video["id"] for video in client.search("cats").videos()] == ["v1", "v2"]
    assert transport.requests[1].params["id"] == "v1,v2"

    client, transport = offline(
        json_response(results), json_response(listing("t1")), json_response(listing("t2"))
    )
    threads = client.search("cats").comments().with_parent("video_id").collect()
    assert [(t["id"], t["video_id"]) for t in threads] == [("t1", "v1"), ("t2", "v2")]
    assert [r.params["videoId"] for r in transport.requests[1:]] == ["v1", "v2"]


def test_search_parameters_get_their_api_names():
    client, transport = offline(json_response(listing()))
    client.search(
        "cats",
        limit=5,
        sort="date",
        since="2026-01-01",
        until="2026-06-01T12:00:00Z",
        region_code="US",
        video_duration="short",
        params={"safeSearch": "none"},
    ).collect()
    assert transport.requests[0].params == {
        "part": "snippet",
        "q": "cats",
        "type": "video",
        "order": "date",
        "publishedAfter": "2026-01-01T00:00:00Z",
        "publishedBefore": "2026-06-01T12:00:00Z",
        "regionCode": "US",
        "videoDuration": "short",
        "safeSearch": "none",
        "maxResults": "5",
    }

    client, transport = offline(json_response(listing()))
    client.channel(BBC_NEWS).search(since="2026-01-01", until="2026-06-01").collect()
    assert transport.requests[0].params == {
        "part": "snippet",
        "type": "video",
        "order": "date",
        "publishedAfter": "2026-01-01T00:00:00Z",
        "publishedBefore": "2026-06-01T00:00:00Z",
        "channelId": BBC_NEWS,
        "maxResults": "50",
    }


def test_what_to_sort_by_is_called_order_by_the_api():
    client, transport = offline(*[json_response(listing()) for _ in range(6)])
    for step in (client.search, client.channel(BBC_NEWS).search, client.video("v1").comments):
        step(sort="relevance").collect()
        step(params={"order": "rating"}).collect()
    assert [request.params["order"] for request in transport.requests] == [
        "relevance",
        "rating",
    ] * 3
    assert all("sort" not in request.params for request in transport.requests)


def test_channel_comments_and_the_popular_chart():
    client, transport = offline(json_response(listing("t1")))
    client.channel(BBC_NEWS).comments(search_terms="gemini", limit=20).collect()
    assert transport.requests[0].params == {
        "part": "id,snippet,replies",
        "allThreadsRelatedToChannelId": BBC_NEWS,
        "searchTerms": "gemini",
        "maxResults": "20",
    }

    client, transport = offline(json_response(listing("v1")))
    client.popular(region_code="AU", category_id="10", limit=200, parts="id").collect()
    assert transport.requests[0].params == {
        "part": "id",
        "chart": "mostPopular",
        "regionCode": "AU",
        "videoCategoryId": "10",
        "maxResults": "50",
    }


def test_query_types():
    client = YouTube("key")
    assert isinstance(client.channel("@a"), Channels)
    assert isinstance(client.channel("@a").videos(), Videos)
    assert isinstance(client.channel("@a").comments(), CommentThreads)
    assert isinstance(client.channel("@a").search(), SearchResults)
    assert isinstance(client.channel("@a").playlists(), Playlists)
    assert isinstance(client.channel("@a").playlists().videos(), Videos)
    assert isinstance(client.video("v"), Videos)
    assert isinstance(client.videos(["v"]).comments(), CommentThreads)
    assert isinstance(client.videos(["v"]).comments().limit(3), CommentThreads)
    assert isinstance(client.popular(), Videos)
    assert isinstance(client.search("a"), SearchResults)
    assert isinstance(client.search("a").videos(), Videos)
    assert isinstance(client.search("a").comments(), CommentThreads)
    assert isinstance(client.playlist("p"), Playlists)
    assert isinstance(client.comment_thread("t"), CommentThreads)
