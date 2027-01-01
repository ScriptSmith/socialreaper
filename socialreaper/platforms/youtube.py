"""YouTube, through the YouTube Data API v3.

Needs an API key from a Google Cloud project that has "YouTube Data API v3"
enabled (free, no review). A key reads public data: channels, videos,
playlists, comment threads and their replies, and search. Anything private to
an account, such as caption text or the list of comments a channel holds for
review, needs OAuth and is not covered here.

YouTube does not limit how fast you ask but how much you ask per day. A
project gets 10,000 units a day, and each request here costs one unit whatever
it returns, so asking for full pages is what keeps a collection cheap. Search
is counted apart: 100 requests a day, 50 results each. Quotas reset at
midnight Pacific Time, and the API never says how much is left.

YouTube's developer policies allow data fetched with an API key to be kept
for 30 days, after which it must be refreshed or deleted.

::

    youtube = YouTube(api_key="...")
    for thread in youtube.channel("@BBCNews").videos(limit=20).comments(limit=100):
        print(thread["snippet"]["topLevelComment"]["snippet"]["textDisplay"])
"""

from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, ClassVar, Literal, Unpack
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..auth import HeaderAuth
from ..client import Client, ClientOptions
from ..exceptions import (
    ApiError,
    AuthenticationError,
    ConfigurationError,
    ForbiddenError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    _CredentialsError,
)
from ..http import Request, Response
from ..query import (
    DONE,
    Common,
    Concat,
    Emit,
    Filtered,
    Fixed,
    Flow,
    Item,
    Limited,
    Nested,
    Node,
    Page,
    Paged,
    Query,
    Skippable,
    State,
    TakeWhile,
    _ungiven,
)
from ..util import (
    When,
    address,
    at_or_after,
    compact,
    filled,
    get,
    handle,
    listify,
    named,
    refuse_empty,
    rfc3339,
    segment,
    split_list,
    unique,
)
from ._several import several, together

__all__ = ["CommentsDisabledError", "ResourceNotFoundError", "YouTube"]

Many = str | Iterable[str] | None
SearchSort = Literal["relevance", "date", "rating", "title", "viewCount", "videoCount"]
CommentSort = Literal["time", "relevance"]
TextFormat = Literal["html", "plainText"]

#: Most ids the API accepts in one lookup, and most items in one page of most lists.
BATCH = 50
#: Most comment threads or comments in one page.
COMMENT_PAGE = 100

CHANNEL_PARTS = ("snippet", "contentDetails", "statistics")
VIDEO_PARTS = ("snippet", "contentDetails", "statistics", "status", "topicDetails")
PLAYLIST_PARTS = ("snippet", "contentDetails", "status")
THREAD_PARTS = "id,snippet,replies"
ITEM_PARTS = "snippet,contentDetails,status"

try:
    _PACIFIC: tzinfo = ZoneInfo("America/Los_Angeles")
except ZoneInfoNotFoundError:  # pragma: no cover - no time zone database, as on bare Windows
    _PACIFIC = timezone(timedelta(hours=-8))

_CHANNEL_ID = re.compile(r"UC[\w-]{22}")
#: YouTube's own sites: the main one, those for embedded videos, for children and for schools,
#: and the one for short links.
SITES = (
    "youtube.com",
    "music.youtube.com",
    "studio.youtube.com",
    "youtube-nocookie.com",
    "youtubekids.com",
    "youtubeeducation.com",
    "youtu.be",
)
#: The addresses that are taken for each kind of thing. See :func:`~socialreaper.util.address`.
_ADDRESSES = {
    "channel": ("/@{handle}/*", "/channel/{id}/*", "/user/{forUsername}/*"),
    "video": (
        "/watch?v={id}",
        "/shorts/{id}",
        "/live/{id}",
        "/embed/{id}",
        "/v/{id}",
        "youtu.be/{id}",
    ),
    "playlist": ("/playlist?list={id}", "/*?list={id}"),
    # That of a reply does not fit, as its id is the one of its thread, a dot and more.
    "comment thread": ("/watch?v={video}&lc={id}",),
}
_TAG = re.compile(r"<[^>]+>")


class CommentsDisabledError(ForbiddenError):
    """Comments are turned off for the video or channel that was asked about."""


class ResourceNotFoundError(NotFoundError):
    """The API reported that a video, channel, playlist or comment in the request does not exist.

    This is YouTube naming the thing it could not find (``videoNotFound``,
    ``playlistNotFound`` and so on), as distinct from a bare 404.
    """


#: Failures that are normal for one video among many: comments turned off, or
#: the video removed since it was listed.
UNAVAILABLE: tuple[type[ApiError], ...] = (CommentsDisabledError, ResourceNotFoundError)

# By the API's own reason, since the status says too little: 403 is an empty
# quota, throttling, comments turned off and a plain refusal, and a bad key is
# a 400. Reasons in capitals come from Google's API front end, the rest from
# YouTube.
_ERRORS: dict[str, type[ApiError]] = {
    "quotaExceeded": QuotaExceededError,
    "dailyLimitExceeded": QuotaExceededError,
    "rateLimitExceeded": RateLimitError,
    "userRateLimitExceeded": RateLimitError,
    "keyInvalid": AuthenticationError,
    "keyExpired": AuthenticationError,
    "API_KEY_INVALID": AuthenticationError,
    # What a request with no usable key at all gets.
    "ACCESS_DENIED": AuthenticationError,
    "commentsDisabled": CommentsDisabledError,
}

# search.list and videos:batchGetStats are counted against quotas of their own.
_BUCKETS = {"search": "search", "videos:batchGetStats": "stats"}


@dataclass(frozen=True)
class _Replies(Paged[Item]):
    """The replies to one thread: those the thread holds, when it holds them all, or the API's.

    A thread with up to five replies holds them all, and gaining or losing
    one between runs moves the thread from one source to the other, so each
    continues from the other's checkpoints. Both name the replies given. A
    place in the API's pages names its request too, as in :class:`Paged`,
    and held replies continue from that request.
    """

    #: The replies the thread holds, or ``None`` to ask the API for them.
    held: tuple[Item, ...] | None = None

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        held = self.held
        if held is not None and not held:
            return None
        if held is None or (state is not None and state.keys() != {"given"}):
            return (yield from super().flow(client, state))
        given = list(state["given"]) if state else []
        items, _ = _ungiven(held, given, self.key)
        for position, (item, name) in enumerate(items, 1):
            given = [*given, name]
            yield Emit(item, DONE if position == len(items) else {"given": given})
        return None


class _Query(Query[Item]):
    _client: YouTube


class Channels(_Query):
    """YouTube channels."""

    def videos(
        self,
        *,
        limit: int | None = None,
        since: When = None,
        parts: Many = None,
        params: Mapping[str, Any] = {},
    ) -> Videos:
        """Each channel's uploaded videos as full video resources, in the order of :meth:`uploads`.

        The videos are listed from the channel's uploads playlist and then
        looked up 50 at a time, which costs two quota units per 50 videos.
        :meth:`uploads` gives the listing alone and :meth:`search` can order
        and filter.

        :param limit: Most videos per channel.
        :param since: Only videos published at or after this time, which count by
            the same dates as in :meth:`uploads`.
        :param parts: The parts of each video to ask for. See :meth:`YouTube.video`.
        """
        client = self._client
        listing: Query[Item] = self.uploads(limit=limit, since=since)
        return listing._look_up(client._videos(parts, params), Videos, size=BATCH, wants=_video_of)

    def uploads(
        self, *, limit: int | None = None, since: When = None, params: Mapping[str, Any] = {}
    ) -> PlaylistItems:
        """The items of each channel's uploads playlist.

        The playlist is newest first, except that a broadcast that is live
        can come before videos published after it. A playlist item
        names its video in ``contentDetails.videoId`` and carries the title,
        description and thumbnails, but no statistics.

        :param limit: Most items per channel.
        :param since: Only videos published at or after this time, by
            ``snippet.publishedAt``. The query stops at the first older one. A
            scheduled broadcast counts by when it was set up, one that is live by
            when it began, and one that is over by when its recording came out.
            Needs the parts ``snippet`` and ``contentDetails``, which are asked
            for unless ``params`` has another ``part``.
        """
        client = self._client
        keep = at_or_after(since, lambda item: [get(item, "snippet.publishedAt")])
        parts = str(params.get("part", ITEM_PARTS))
        if keep and not ("snippet" in parts and "contentDetails" in parts):
            raise ConfigurationError("since needs the parts snippet and contentDetails")

        def items(channel: Item) -> Node[Item]:
            related = (channel.get("contentDetails") or {}).get("relatedPlaylists") or {}
            if not related.get("uploads"):
                return Fixed([])
            return client._playlist_items(related["uploads"], limit, params, keep)

        def child(channel: Item) -> Node[Item]:
            if "contentDetails" in channel:
                return items(channel)
            # A channel named by its id, or fetched without this part: ask for
            # the one part that holds the playlist id.
            lookup = client._one(
                "channels", "channel", {"part": "contentDetails", "id": self._key(channel)}
            )
            return Nested(lookup, items)

        # The uploads playlist of a channel that has never uploaded may not exist.
        return self._each(child, PlaylistItems, skip=(ResourceNotFoundError,))

    def comments(
        self,
        *,
        limit: int | None = None,
        search_terms: str | None = None,
        text_format: TextFormat | None = None,
        params: Mapping[str, Any] = {},
    ) -> CommentThreads:
        """The comment threads on all of each channel's videos, newest first.

        This is one list for the whole channel, 100 threads per request,
        which costs far less than asking video by video. A channel with
        comments turned off is skipped with a warning. So is a channel id
        that does not exist, because the API gives the same answer for both.
        The list can include threads that YouTube is holding for review,
        marked by ``moderationStatus`` in the top-level comment.

        :param limit: Most threads per channel.
        :param search_terms: Only threads that contain this text.
        :param text_format: ``html`` (the API's default) or ``plainText``, for
            each comment's ``textDisplay``.
        """
        return _threads(
            self, "allThreadsRelatedToChannelId", limit, None, search_terms, text_format, params
        )

    def search(
        self,
        query: str | None = None,
        *,
        limit: int | None = None,
        sort: SearchSort = "date",
        type: str = "video",
        since: When = None,
        until: When = None,
        params: Mapping[str, Any] = {},
    ) -> SearchResults:
        """Search within each channel. This is how socialreaper 1.x listed a channel's videos.

        Unlike :meth:`videos` it can sort and filter by date, but every
        request counts against the search quota of 100 a day. Other
        ``search.list`` parameters can be given by their API names.

        :param query: Text to search for. Without it, everything on the channel matches.
        :param limit: Most results per channel.
        :param sort: ``date``, ``rating``, ``relevance``, ``title``, ``viewCount``
            or, for channels, ``videoCount``.
        :param type: ``video``, ``playlist`` or ``channel``, or several separated by commas.
        :param since: Only results published at or after this time.
        :param until: Only results published before this time.
        """
        client = self._client
        options = _search_options(
            q=query,
            type=type,
            order=sort,
            publishedAfter=rfc3339(since),
            publishedBefore=rfc3339(until),
        )
        return self._each(
            lambda channel: client._search(
                limit, {**options, "channelId": self._key(channel), **params}
            ),
            SearchResults,
        )

    def playlists(
        self, *, limit: int | None = None, parts: Many = None, params: Mapping[str, Any] = {}
    ) -> Playlists:
        """Each channel's public playlists.

        :param limit: Most playlists per channel.
        :param parts: The parts of each playlist to ask for. See :meth:`YouTube.playlist`.
        """
        client = self._client
        part = _parts(parts, PLAYLIST_PARTS)
        return self._each(
            lambda channel: client._list(
                "playlists",
                limit,
                BATCH,
                {"part": part, "channelId": self._key(channel), **params},
            ),
            Playlists,
        )


class Videos(_Query):
    """YouTube videos."""

    _common = Common(
        id="id",
        url=lambda video: _watch_url(video["id"]),
        author="snippet.channelTitle",
        created_at="snippet.publishedAt",
        title="snippet.title",
        text="snippet.description",
    )

    def comments(
        self,
        *,
        limit: int | None = None,
        sort: CommentSort = "time",
        search_terms: str | None = None,
        text_format: TextFormat | None = None,
        params: Mapping[str, Any] = {},
    ) -> CommentThreads:
        """The comment threads on each video.

        A thread holds its top-level comment and up to five replies;
        :meth:`CommentThreads.replies` gives all of them. A video with
        comments turned off, or one removed since it was listed, is skipped
        with a warning.

        :param limit: Most threads per video.
        :param sort: ``time`` (newest first) or ``relevance``.
        :param search_terms: Only threads that contain this text. Not when
            sorting by relevance.
        :param text_format: ``html`` (the API's default) or ``plainText``, for
            each comment's ``textDisplay``.
        """
        return _threads(self, "videoId", limit, sort, search_terms, text_format, params)


class SearchResults(_Query):
    """Search results: references to videos, channels or playlists with a snippet of each."""

    _common = Common(
        id=["id.videoId", "id.channelId", "id.playlistId"],
        url=lambda result: _result_url(result["id"]),
        author="snippet.channelTitle",
        created_at="snippet.publishedAt",
        title="snippet.title",
        text="snippet.description",
    )

    def _key(self, item: Item) -> Any:
        # A result's id is an object: {"kind": "youtube#video", "videoId": ...}.
        found = item.get("id")
        return found.get("videoId") if isinstance(found, dict) else found

    def videos(self, *, parts: Many = None, params: Mapping[str, Any] = {}) -> Videos:
        """The full video resource of each result that is a video, 50 per request.

        Search results carry no statistics or duration; this adds them.

        :param parts: The parts of each video to ask for. See :meth:`YouTube.video`.
        """
        return self._look_up(self._client._videos(parts, params), Videos, size=BATCH)

    def comments(
        self,
        *,
        limit: int | None = None,
        sort: CommentSort = "time",
        search_terms: str | None = None,
        text_format: TextFormat | None = None,
        params: Mapping[str, Any] = {},
    ) -> CommentThreads:
        """The comment threads on each result that is a video.

        :param limit: Most threads per video.
        :param sort: ``time`` (newest first) or ``relevance``.
        :param search_terms: Only threads that contain this text. Not when
            sorting by relevance.
        :param text_format: ``html`` (the API's default) or ``plainText``, for
            each comment's ``textDisplay``.
        """
        return _threads(self, "videoId", limit, sort, search_terms, text_format, params)


class CommentThreads(_Query):
    """Comment threads: a top-level comment and the first few replies to it."""

    _common = Common(
        id="id",
        url=lambda thread: _comment_url(thread["snippet"], thread["id"]),
        author="snippet.topLevelComment.snippet.authorDisplayName",
        created_at="snippet.topLevelComment.snippet.publishedAt",
        text=[
            "snippet.topLevelComment.snippet.textOriginal",
            "snippet.topLevelComment.snippet.textDisplay",
        ],
    )

    # The textFormat the threads were asked for, so that replies match them.
    _text_format: str | None = None

    def _copy(self, node: Node[Any]) -> CommentThreads:
        query = super()._copy(node)
        query._text_format = self._text_format
        return query

    def replies(
        self,
        *,
        limit: int | None = None,
        text_format: TextFormat | None = None,
        params: Mapping[str, Any] = {},
    ) -> Comments:
        """All the replies to each thread's top-level comment.

        A thread already holds up to five replies. When those are all there
        are, they are used as they are and no request is made. Replies that had
        to be fetched do not carry ``snippet.videoId``;
        :meth:`~socialreaper.Query.with_parent` adds the thread's id to each.

        :param limit: Most replies per thread.
        :param text_format: ``html`` or ``plainText``. The default is what the
            threads were asked for.
        """
        client = self._client
        wanted = text_format or self._text_format
        # Replies that came inside a thread are formatted as the thread was,
        # which is html unless it asked for something else.
        reusable = not params and (wanted or "html") == (self._text_format or "html")

        def child(thread: Item) -> Node[Item]:
            total = (thread.get("snippet") or {}).get("totalReplyCount")
            inside = (thread.get("replies") or {}).get("comments") or []
            held: tuple[Item, ...] | None = None
            if total == 0:
                held = ()
            elif reusable and len(inside) == total:
                held = tuple(inside)
            options = {
                "part": "id,snippet",
                "parentId": self._key(thread),
                "textFormat": wanted,
                **params,
            }
            options.setdefault("maxResults", client._page_size(limit, COMMENT_PAGE))
            replies = _Replies(Request("GET", "comments", options), client._page, held=held)
            return Limited(replies, limit)

        return self._each(child, Comments, skip=(ResourceNotFoundError,))


class Comments(_Query):
    """Replies to comments."""

    _common = Common(
        id="id",
        url=lambda comment: _comment_url(comment["snippet"], comment["id"]),
        author="snippet.authorDisplayName",
        created_at="snippet.publishedAt",
        text=["snippet.textOriginal", "snippet.textDisplay"],
    )


class PlaylistItems(_Query):
    """The entries of playlists, each of which names a video."""

    # Of the video. The entry has an id, a time and a channel of its own, those of the playlist.
    _common = Common(
        id=lambda item: _video_of(item),
        url=lambda item: _watch_url(_video_of(item)),
        author="snippet.videoOwnerChannelTitle",
        created_at="contentDetails.videoPublishedAt",
        title="snippet.title",
        text="snippet.description",
    )


class Playlists(_Query):
    """YouTube playlists."""

    def items(self, *, limit: int | None = None, params: Mapping[str, Any] = {}) -> PlaylistItems:
        """The items of each playlist, in playlist order.

        A playlist item names its video in ``contentDetails.videoId``. Videos
        that have since been deleted or made private stay listed, with a
        placeholder title.

        :param limit: Most items per playlist.
        """
        client = self._client
        return self._each(
            lambda playlist: client._playlist_items(self._key(playlist), limit, params),
            PlaylistItems,
        )

    def videos(
        self, *, limit: int | None = None, parts: Many = None, params: Mapping[str, Any] = {}
    ) -> Videos:
        """The videos in each playlist, as full video resources.

        Deleted and private videos are left out.

        :param limit: Most playlist items to look up per playlist.
        :param parts: The parts of each video to ask for. See :meth:`YouTube.video`.
        """
        client = self._client
        listing: Query[Item] = self.items(limit=limit)
        return listing._look_up(client._videos(parts, params), Videos, size=BATCH, wants=_video_of)


def _threads(
    query: _Query,
    field: str,
    limit: int | None,
    sort: str | None,
    search_terms: str | None,
    text_format: str | None,
    params: Mapping[str, Any],
) -> CommentThreads:
    """The ``commentThreads.list`` edge shared by channels, videos and search results."""
    options = {
        **compact({"order": sort, "searchTerms": search_terms, "textFormat": text_format}),
        **params,
    }
    if options.get("order") == "relevance" and options.get("searchTerms"):
        raise ConfigurationError("search_terms cannot be combined with sorting by relevance")
    client = query._client

    def child(parent: Item) -> Node[Item]:
        key = query._key(parent)
        if not key:
            # A search result that is a channel or a playlist.
            return Fixed([])
        return client._list(
            "commentThreads",
            limit,
            COMMENT_PAGE,
            {"part": THREAD_PARTS, field: key, **options},
        )

    threads = query._each(child, CommentThreads, skip=UNAVAILABLE)
    threads._text_format = options.get("textFormat")
    return threads


def _search_options(**options: Any) -> dict[str, Any]:
    return {"part": "snippet", **compact(options)}


def _parts(parts: Many, default: Iterable[str]) -> str:
    return ",".join(listify(parts) or default)


def _video_of(item: Item) -> str | None:
    """The id of the video a playlist item stands for."""
    found = (item.get("contentDetails") or {}).get("videoId")
    return found or ((item.get("snippet") or {}).get("resourceId") or {}).get("videoId")


def _is_live(item: Item) -> bool:
    """Whether an item of an uploads playlist is a broadcast that is live.

    Its own date is when the broadcast began, and that of its video is earlier. Any other
    video has the same date twice.
    """
    published = get(item, "contentDetails.videoPublishedAt")
    return published is not None and published != get(item, "snippet.publishedAt")


def _plain(text: str) -> str:
    """An error message without the HTML that YouTube puts in some of them."""
    return html.unescape(_TAG.sub("", text)).strip()


def _problem(body: Any) -> tuple[str | None, str]:
    """The reason and the message in an error response."""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return None, ""
    errors = error.get("errors")
    first = errors[0] if isinstance(errors, list) and errors else None
    reason = first.get("reason") if isinstance(first, dict) else None
    # Google's API front end reports a generic reason there ("badRequest") and
    # the precise one ("API_KEY_INVALID") in details. A precise one that is
    # not known here does not replace a known one, such as rateLimitExceeded.
    details = error.get("details")
    for detail in details if isinstance(details, list) else ():
        if isinstance(detail, dict) and detail.get("reason"):
            if _kind(detail["reason"]) is not None or _kind(reason) is None:
                reason = detail["reason"]
            break
    return (str(reason) if reason else None), _plain(str(error.get("message") or ""))


def _kind(reason: Any) -> type[ApiError] | None:
    """The error class for a reason, if the client knows the reason."""
    text = str(reason or "")
    kind = _ERRORS.get(text)
    if kind is None and text.endswith("NotFound"):
        kind = ResourceNotFoundError
    return kind


def _watch_url(video: Any) -> str | None:
    """The address of a video."""
    return f"https://www.youtube.com/watch?v={segment(video)}" if video else None


def _comment_url(snippet: Mapping[str, Any], id: str) -> str | None:
    """The address that opens a video at one comment. Some comments do not name their video."""
    watch = _watch_url(snippet.get("videoId"))
    return f"{watch}&lc={segment(id)}" if watch else None


def _result_url(id: Mapping[str, Any]) -> str | None:
    """The address of what a search result is about."""
    if id.get("channelId"):
        return f"https://www.youtube.com/channel/{segment(id['channelId'])}"
    if id.get("playlistId"):
        return f"https://www.youtube.com/playlist?list={segment(id['playlistId'])}"
    return _watch_url(id.get("videoId"))


def _until_reset(now: float) -> float:
    """Seconds from ``now`` to the next midnight Pacific Time, when daily quotas reset."""
    local = datetime.fromtimestamp(now, _PACIFIC)
    midnight = (local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(0.0, midnight.timestamp() - now)


def _channel_selector(channel: str) -> dict[str, str]:
    """The ``channels.list`` filter for a channel given as an id, a handle or an address."""
    found = address(channel, "channel", _ADDRESSES, *SITES)
    if found is None:
        text = str(channel).strip()
        found = {"id": text} if _CHANNEL_ID.fullmatch(text) else {"handle": handle(text)}
    return {"forHandle": f"@{found['handle']}"} if "handle" in found else found


def _typed_id(value: str, kind: str) -> str:
    """The id of a video, a playlist or a comment thread, from the id or the address."""
    return str(named(value, kind, _ADDRESSES, *SITES)).strip()


class YouTube(Client):
    """Client for the YouTube Data API v3.

    On the command line::

        socialreaper youtube channel @BBCNews videos --limit 10

    :param api_key: An API key from a Google Cloud project with the YouTube
        Data API v3 enabled. It is sent in the ``X-Goog-Api-Key`` header.
    :param options: See :class:`~socialreaper.ClientOptions`.
    """

    name: ClassVar[str] = "youtube"
    title: ClassVar[str] = "YouTube"
    base_url: ClassVar[str] = "https://www.googleapis.com/youtube/v3"
    env: ClassVar[tuple[str, ...]] = ("api_key",)
    _page_size_param: ClassVar[str | None] = "maxResults"

    def __init__(self, api_key: str, **options: Unpack[ClientOptions]) -> None:
        if not api_key:
            raise _CredentialsError("YouTube needs an api_key")
        super().__init__(HeaderAuth("X-Goog-Api-Key", api_key), **options)

    # -- hooks ---------------------------------------------------------------

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        if not isinstance(body, dict):
            return Page([])
        # A list with no matches can come without "items" at all.
        items: list[Item] = list(body.get("items") or [])
        token = body.get("nextPageToken")
        following = response.request.with_params(pageToken=token) if token else None
        return Page(items, following)

    def _error(self, response: Response) -> ApiError | None:
        if response.ok:
            return None
        reason, message = _problem(response.json_or_none())
        kind = _kind(reason)
        wait = None
        if kind is QuotaExceededError:
            # The response says nothing about when; the documented reset is
            # midnight Pacific Time.
            wait = _until_reset(self._time())
        return self._failure(response, kind, message=message, code=reason, retry_after=wait)

    def _bucket(self, request: Request) -> str:
        endpoint = request.url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        return _BUCKETS.get(endpoint, "main")

    # -- building blocks -----------------------------------------------------

    def _list(
        self, path: str, limit: int | None, maximum: int, params: Mapping[str, Any]
    ) -> Node[Item]:
        """A node for a list endpoint, with the page size set from ``limit``."""
        options = {"maxResults": self._page_size(limit, maximum), **params}
        return Limited(Paged(Request("GET", path, options), self._page), limit)

    def _in_order(self, ids: list[str]) -> Callable[[Response], Page[Item]]:
        """A page parser that puts looked-up resources in the order of ``ids``.

        The API leaves out ids it cannot find and does not promise to keep
        the order of the rest.
        """
        rank = {found: position for position, found in enumerate(ids)}

        def parse(response: Response) -> Page[Item]:
            page = self._page(response)
            items = sorted(page.items, key=lambda item: rank.get(item.get("id"), len(rank)))
            return Page(items, page.next)

        return parse

    def _one(self, path: str, what: str, params: Mapping[str, Any]) -> Node[Item]:
        """A node for one resource that must exist. The API answers 200 and no items if not."""

        def parse(response: Response) -> Page[Item]:
            page = self._page(response)
            if not page.items:
                raise self._failure(response, NotFoundError, message=f"no such {what}")
            return Page(page.items[:1])

        return Skippable(Paged(Request("GET", path, params), parse))

    def _videos(self, parts: Many, params: Mapping[str, Any]) -> Callable[[list[str]], Node[Item]]:
        """What makes the node for up to 50 videos by id, in one request, in the order asked for."""
        return self._by_id("videos", {"part": _parts(parts, VIDEO_PARTS), **params})

    def _by_id(self, path: str, options: dict[str, Any]) -> Callable[[list[str]], Node[Item]]:
        """What makes the node for some resources by id, in one request, in the order asked for."""

        def fetch(ids: list[str]) -> Node[Item]:
            request = Request("GET", path, {**options, "id": ",".join(ids)})
            return Paged(request, self._in_order(ids))

        return fetch

    def _playlist_items(
        self,
        playlist: str,
        limit: int | None,
        params: Mapping[str, Any],
        keep: Callable[[Item], bool] | None = None,
    ) -> Node[Item]:
        """A node for a playlist, up to the first item that ``keep`` turns down."""
        options = {
            "maxResults": self._page_size(limit, BATCH),
            "part": ITEM_PARTS,
            "playlistId": playlist,
            **params,
        }
        items: Node[Item] = Paged(Request("GET", "playlistItems", options), self._page)
        if keep:
            # A live broadcast can come before newer videos, so an old one does not end the list.
            items = Filtered(TakeWhile(items, lambda item: keep(item) or _is_live(item)), keep)
        return Limited(items, limit)

    def _search(self, limit: int | None, params: Mapping[str, Any]) -> Node[Item]:
        return self._list("search", limit, BATCH, params)

    # -- starting points -----------------------------------------------------

    def channel(
        self,
        channel: str | None = None,
        *,
        username: str | None = None,
        parts: Many = None,
        params: Mapping[str, Any] = {},
    ) -> Channels:
        """One channel, by id, by handle or by legacy username.

        Given an id, edges such as ``.comments()`` skip the lookup and go
        straight to their own request.

        :param channel: A channel id (``UC...``), a handle with or without its
            ``@``, or a ``youtube.com`` URL of the form ``/channel/<id>``,
            ``/@handle`` or ``/user/<name>``.
        :param username: A legacy username, as in ``youtube.com/user/<name>``,
            instead of ``channel``. Many channels have none.
        :param parts: The parts of the channel to ask for. The default is
            ``snippet``, ``contentDetails`` and ``statistics``; the others are
            ``brandingSettings``, ``localizations``, ``status`` and ``topicDetails``.
        :raises NotFoundError: When iterated, if there is no such channel.
        """
        if (channel is None) == (username is None):
            raise ConfigurationError("give a channel or a username")
        if username is not None:
            selector = {"forUsername": filled(username)}
        else:
            selector = _channel_selector(channel or "")
        part = _parts(parts, CHANNEL_PARTS)
        node = self._one("channels", "channel", {"part": part, **selector, **params})
        known = Fixed([{"id": selector["id"]}]) if "id" in selector else None
        return Channels(self, node, known=known)

    def channels(
        self,
        channels: Many = None,
        *,
        usernames: Many = None,
        parts: Many = None,
        params: Mapping[str, Any] = {},
    ) -> Channels:
        """Several channels, by id, by handle or by legacy username. Unknown ones are left out.

        Ids are looked up 50 per request and come first. Handles take a request
        each, and so do usernames, which come last.

        :param channels: Ids, handles or URLs of channels, as for :meth:`channel`.
        :param usernames: Legacy usernames.
        :param parts: The parts of each channel to ask for. See :meth:`channel`.
        """
        options = {"part": _parts(parts, CHANNEL_PARTS), **params}
        named: dict[str, list[str]] = {"id": [], "forHandle": [], "forUsername": []}
        for channel in split_list(channels):
            for selector, name in _channel_selector(channel).items():
                named[selector].append(name)
        named["forUsername"] += split_list(usernames)

        def by_name(selector: str) -> Node[Item]:
            return several(
                named[selector],
                lambda name: self._one("channels", "channel", {**options, selector: name}),
            )

        # Without maxResults the API documents five results a page.
        ids = self._by_id("channels", {"maxResults": BATCH, **options})
        lookup = together(named["id"], ids, BATCH)
        return Channels(self, Concat([lookup, by_name("forHandle"), by_name("forUsername")]))

    def video(self, video: str, /, *, parts: Many = None, params: Mapping[str, Any] = {}) -> Videos:
        """One video, by id or by URL.

        ``.comments()`` skips the lookup and goes straight to its own request.

        :param video: A video id, or a watch, Shorts, live, embed or ``youtu.be`` URL.
        :param parts: The parts of the video to ask for. The default is
            ``snippet``, ``contentDetails``, ``statistics``, ``status`` and
            ``topicDetails``; the others are ``liveStreamingDetails``,
            ``localizations``, ``paidProductPlacementDetails``, ``player`` and
            ``recordingDetails``.
        :raises NotFoundError: When iterated, if there is no such video.
        """
        found = _typed_id(video, "video")
        part = _parts(parts, VIDEO_PARTS)
        node = self._one("videos", "video", {"part": part, "id": found, **params})
        return Videos(self, node, known=Fixed([{"id": found}]))

    def videos(
        self, videos: Many, /, *, parts: Many = None, params: Mapping[str, Any] = {}
    ) -> Videos:
        """Several videos, by id or by URL, 50 per request. Unknown ones are left out.

        :param videos: Video ids or URLs.
        :param parts: The parts of each video to ask for. See :meth:`video`.
        """
        ids = unique(_typed_id(video, "video") for video in split_list(videos))
        node = together(ids, self._videos(parts, params), BATCH)
        return Videos(self, node, known=Fixed([{"id": found} for found in ids]))

    def popular(
        self,
        *,
        limit: int | None = None,
        region_code: str = "US",
        category_id: str | None = None,
        parts: Many = None,
        params: Mapping[str, Any] = {},
    ) -> Videos:
        """The most popular videos in a country: YouTube's ``mostPopular`` chart.

        Since July 2025 the chart is drawn from trending music, film and gaming.

        :param limit: Most videos to return.
        :param region_code: The country, as an ISO 3166-1 alpha-2 code.
        :param category_id: Only this video category. The ``videoCategories``
            endpoint lists them.
        :param parts: The parts of each video to ask for. See :meth:`video`.
        """
        refuse_empty(region_code=region_code, category_id=category_id)
        options = compact(
            {
                "part": _parts(parts, VIDEO_PARTS),
                "chart": "mostPopular",
                "regionCode": region_code,
                "videoCategoryId": category_id,
            }
        )
        return Videos(self, self._list("videos", limit, BATCH, {**options, **params}))

    def playlist(
        self, playlist: str, /, *, parts: Many = None, params: Mapping[str, Any] = {}
    ) -> Playlists:
        """One playlist, by id or by URL.

        ``.items()`` and ``.videos()`` skip the lookup and go straight to
        their own requests.

        :param playlist: A playlist id, or a URL with ``list=`` in it.
        :param parts: The parts of the playlist to ask for. The default is
            ``snippet``, ``contentDetails`` and ``status``; the others are
            ``localizations`` and ``player``.
        :raises NotFoundError: When iterated, if there is no such playlist.
        """
        found = _typed_id(playlist, "playlist")
        part = _parts(parts, PLAYLIST_PARTS)
        node = self._one("playlists", "playlist", {"part": part, "id": found, **params})
        return Playlists(self, node, known=Fixed([{"id": found}]))

    def comment_thread(
        self,
        thread: str,
        /,
        *,
        text_format: TextFormat | None = None,
        params: Mapping[str, Any] = {},
    ) -> CommentThreads:
        """One comment thread by id, which is also the id of its top-level comment.

        ``.replies()`` skips the lookup and goes straight to its own request.

        :param thread: The thread's id, or the address that YouTube gives for its
            first comment, ``https://www.youtube.com/watch?v=<id>&lc=<id>``.
        :param text_format: ``html`` (the API's default) or ``plainText``, for
            each comment's ``textDisplay``.
        :raises NotFoundError: When iterated, if there is no such thread.
        """
        found = _typed_id(thread, "comment thread")
        options = compact({"part": THREAD_PARTS, "id": found, "textFormat": text_format})
        node = self._one("commentThreads", "comment thread", {**options, **params})
        query = CommentThreads(self, node, known=Fixed([{"id": found}]))
        query._text_format = params.get("textFormat", text_format)
        return query

    def search(
        self,
        query: str | None = None,
        *,
        limit: int | None = None,
        type: str = "video",
        sort: SearchSort = "relevance",
        channel_id: str | None = None,
        since: When = None,
        until: When = None,
        region_code: str | None = None,
        relevance_language: str | None = None,
        safe_search: Literal["moderate", "none", "strict"] | None = None,
        event_type: Literal["live", "upcoming", "completed", "none"] | None = None,
        video_duration: Literal["short", "medium", "long", "any"] | None = None,
        video_definition: Literal["high", "standard", "any"] | None = None,
        video_caption: Literal["closedCaption", "none", "any"] | None = None,
        video_license: Literal["creativeCommon", "youtube", "any"] | None = None,
        video_category_id: str | None = None,
        location: str | None = None,
        location_radius: str | None = None,
        topic_id: str | None = None,
        params: Mapping[str, Any] = {},
    ) -> SearchResults:
        """Search YouTube for videos, channels or playlists.

        Each request returns up to 50 results and counts against the search
        quota, 100 requests a day unless the project has been given more. A
        result holds an id and a snippet; ``.videos()`` gets the full
        resources. The filters that start with ``video`` and ``event_type``
        only work when ``type`` is ``video``.

        :param query: Text to search for. ``-word`` excludes and ``a|b`` matches either.
        :param limit: Most results to return.
        :param type: ``video``, ``channel`` or ``playlist``, or several separated by commas.
        :param sort: ``relevance``, ``date``, ``rating``, ``title``, ``viewCount``
            or, for channels, ``videoCount``.
        :param channel_id: Only results from this channel.
        :param since: Only results published at or after this time.
        :param until: Only results published before this time.
        :param region_code: Results as a viewer in this country would get them
            (ISO 3166-1 alpha-2). Without it the API goes by where the request
            comes from.
        :param relevance_language: Prefer results in this language (ISO 639-1).
        :param safe_search: ``moderate`` (the API's default), ``none`` or ``strict``.
        :param event_type: ``live``, ``upcoming`` or ``completed`` broadcasts
            only. The API also lists ``none``, without saying what it does.
        :param video_duration: ``short`` (under 4 minutes), ``medium``, ``long``
            (over 20) or ``any``.
        :param video_definition: ``high``, ``standard`` or ``any``.
        :param video_caption: ``closedCaption``, ``none`` or ``any``.
        :param video_license: ``creativeCommon``, ``youtube`` or ``any``.
        :param video_category_id: Only videos in this category.
        :param location: Only videos recorded near this point, as ``"lat,long"``.
            Needs ``location_radius``.
        :param location_radius: How near, such as ``"10km"`` or ``"5mi"``.
        :param topic_id: Only results about this topic, by its Freebase id.
        """
        refuse_empty(
            channel_id=channel_id,
            region_code=region_code,
            relevance_language=relevance_language,
            video_category_id=video_category_id,
            topic_id=topic_id,
        )
        options = _search_options(
            q=query,
            type=type,
            order=sort,
            channelId=channel_id,
            publishedAfter=rfc3339(since),
            publishedBefore=rfc3339(until),
            regionCode=region_code,
            relevanceLanguage=relevance_language,
            safeSearch=safe_search,
            eventType=event_type,
            videoDuration=video_duration,
            videoDefinition=video_definition,
            videoCaption=video_caption,
            videoLicense=video_license,
            videoCategoryId=video_category_id,
            location=location,
            locationRadius=location_radius,
            topicId=topic_id,
        )
        return SearchResults(self, self._search(limit, {**options, **params}))
