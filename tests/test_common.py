"""query.common(): the same few values from the posts of every platform. All items are invented."""

from __future__ import annotations

import copy
import inspect
import itertools
import json
import sys
from collections.abc import Iterator
from typing import Any

import pytest

from socialreaper import (
    Bluesky,
    Client,
    ConfigurationError,
    Facebook,
    GitHub,
    Item,
    Kick,
    Mastodon,
    Pinterest,
    Query,
    StackExchange,
    Threads,
    Tumblr,
    Twitch,
    X,
    YouTube,
)
from socialreaper.platforms import all_platforms
from socialreaper.query import Common, Fixed
from socialreaper.testing import MockTransport, json_response
from socialreaper.tools import write_csv

KEYS = ["platform", "id", "url", "author", "created_at", "text"]

ARGUMENTS: dict[type[Client], dict[str, str]] = {
    Facebook: {"access_token": "t"},
    Kick: {"access_token": "t"},
    Mastodon: {"instance_url": "m.test"},
    Pinterest: {"access_token": "t"},
    Threads: {"access_token": "t"},
    Tumblr: {"api_key": "k"},
    Twitch: {"access_token": "t", "client_id": "i"},
    X: {"bearer_token": "t"},
    YouTube: {"api_key": "k"},
}


def make(cls: type[Client], *responses: Any) -> Any:
    return cls(transport=MockTransport(list(responses)), **ARGUMENTS.get(cls, {}))


SKY = {
    "uri": "at://did:plc:a/app.bsky.feed.post/3k",
    "author": {"did": "did:plc:a", "handle": "ann.example", "displayName": "Ann"},
    "record": {"text": "Hello", "createdAt": "2026-01-31T10:30:00.123+01:00"},
    "indexedAt": "2026-01-31T09:31:00Z",
}
TOOT = {
    "id": "1",
    "url": "https://m.test/@ann/1",
    "uri": "https://m.test/users/ann/statuses/1",
    "account": {"acct": "ann", "display_name": "Ann"},
    "created_at": "2026-01-31T09:30:00.000Z",
    "content": "<p>Hello</p>",
    "reblog": None,
}
COMMENT = {
    "authorDisplayName": "@ann",
    "publishedAt": "2026-01-31T09:30:00Z",
    "textDisplay": "a &amp; b",
    "textOriginal": "a & b",
}
SNIPPET = {
    "title": "A title",
    "description": "What it shows",
    "channelTitle": "Ann",
    "publishedAt": "2026-01-31T09:30:00Z",
}
WATCH = "https://www.youtube.com/watch?v=v1"
OWNER = {"display_name": "Ann", "user_id": 7}
WHEN = 1769851800

#: For each class of posts or the like, items and what is to come out: the id, the address,
#: the author, the text and, if it is not the usual one, the time.
EXAMPLES: dict[str, list[tuple[Item, tuple[str | None, ...]]]] = {
    "bluesky Posts": [
        (SKY, (SKY["uri"], "https://bsky.app/profile/did:plc:a/post/3k", "ann.example", "Hello")),
        (
            {"post": SKY, "reason": {"$type": "app.bsky.feed.defs#reasonRepost"}},
            (SKY["uri"], "https://bsky.app/profile/did:plc:a/post/3k", "ann.example", "Hello"),
        ),
        (
            {"uri": SKY["uri"], "notFound": True},
            (SKY["uri"], "https://bsky.app/profile/did:plc:a/post/3k", None, None, None),
        ),
    ],
    "facebook Posts": [
        (
            {
                "id": "1_2",
                "message": "Hello",
                "created_time": "2026-01-31T09:30:00+0000",
                "from": {"id": "1", "name": "Ann"},
                "permalink_url": "https://www.facebook.com/1/posts/2",
            },
            ("1_2", "https://www.facebook.com/1/posts/2", "Ann", "Hello"),
        ),
        # Without fields, the API gives neither the author nor the address.
        (
            {"id": "1_2", "message": "Hello", "created_time": "2026-01-31T09:30:00+0000"},
            ("1_2", None, None, "Hello"),
        ),
    ],
    "facebook Comments": [
        (
            {
                "id": "2_3",
                "message": "Hello",
                "created_time": "2026-01-31T09:30:00+0000",
                "from": {"id": "1", "name": "Ann"},
                "permalink_url": "https://www.facebook.com/1/posts/2?comment_id=3",
            },
            ("2_3", "https://www.facebook.com/1/posts/2?comment_id=3", "Ann", "Hello"),
        )
    ],
    "facebook Photos": [
        (
            {
                "id": "4",
                "name": "Hello",
                "created_time": "2026-01-31T09:30:00+0000",
                "from": {"id": "1", "name": "Ann"},
                "link": "https://www.facebook.com/photo.php?fbid=4",
            },
            ("4", "https://www.facebook.com/photo.php?fbid=4", "Ann", "Hello"),
        )
    ],
    "facebook Videos": [
        (
            {
                "id": "5",
                "title": "A title",
                "description": "Hello",
                "created_time": "2026-01-31T09:30:00+0000",
                "from": {"id": "1", "name": "Ann"},
                "permalink_url": "/1/videos/5/",
            },
            ("5", "https://www.facebook.com/1/videos/5/", "Ann", "A title\n\nHello"),
        )
    ],
    "github Issues": [
        (
            {
                "id": 123,
                "number": 5,
                "html_url": "https://github.com/o/r/issues/5",
                "url": "https://api.github.com/repos/o/r/issues/5",
                "user": {"login": "ann"},
                "created_at": "2026-01-31T09:30:00Z",
                "title": "It breaks",
                "body": "Every time.",
            },
            ("123", "https://github.com/o/r/issues/5", "ann", "It breaks\n\nEvery time."),
        ),
        # By an account that was deleted, and without a body.
        (
            {
                "id": 124,
                "html_url": "https://github.com/o/r/issues/6",
                "user": None,
                "created_at": "2026-01-31T09:30:00Z",
                "title": "It breaks",
                "body": None,
            },
            ("124", "https://github.com/o/r/issues/6", None, "It breaks"),
        ),
    ],
    "github Comments": [
        (
            {
                "id": 9,
                "html_url": "https://github.com/o/r/issues/5#issuecomment-9",
                "user": {"login": "ann"},
                "created_at": "2026-01-31T09:30:00Z",
                "body": "Me too",
            },
            ("9", "https://github.com/o/r/issues/5#issuecomment-9", "ann", "Me too"),
        )
    ],
    "github Discussions": [
        (
            {
                "id": "D_1",
                "url": "https://github.com/o/r/discussions/7",
                "author": {"login": "ann"},
                "createdAt": "2026-01-31T09:30:00Z",
                "title": "How?",
                "body": "Like this?",
            },
            ("D_1", "https://github.com/o/r/discussions/7", "ann", "How?\n\nLike this?"),
        )
    ],
    "hackernews Items": [
        (
            {
                "id": 8,
                "type": "story",
                "by": "ann",
                "time": WHEN,
                "title": "A story",
                "url": "https://example.com/story",
            },
            ("8", "https://news.ycombinator.com/item?id=8", "ann", "A story"),
        ),
        (
            {
                "id": 9,
                "type": "story",
                "by": "ann",
                "time": WHEN,
                "title": "Ask HN",
                "text": "Why?",
            },
            ("9", "https://news.ycombinator.com/item?id=9", "ann", "Ask HN\n\nWhy?"),
        ),
        (
            {"objectID": "10", "author": "ann", "created_at_i": WHEN, "comment_text": "Because"},
            ("10", "https://news.ycombinator.com/item?id=10", "ann", "Because"),
        ),
        # A comment of conversation() has the keys of a story, with nothing in them.
        (
            {"id": 11, "author": "ann", "created_at_i": WHEN, "text": "I see", "title": None},
            ("11", "https://news.ycombinator.com/item?id=11", "ann", "I see"),
        ),
        (
            {"id": 12, "type": "comment", "deleted": True, "time": WHEN},
            ("12", "https://news.ycombinator.com/item?id=12", None, None),
        ),
    ],
    "mastodon Statuses": [
        (TOOT, ("1", "https://m.test/@ann/1", "ann", "<p>Hello</p>")),
        # A boost by somebody else, at another time, is the status that it boosts.
        (
            {
                "id": "2",
                "url": None,
                "uri": "https://m.test/users/bob/statuses/2/activity",
                "account": {"acct": "bob"},
                "created_at": "2026-02-01T00:00:00.000Z",
                "content": "<p>Hello</p>",
                "reblog": TOOT,
            },
            ("1", "https://m.test/@ann/1", "ann", "<p>Hello</p>"),
        ),
        # From a server that gives no page for it.
        (
            {**TOOT, "url": None, "content": ""},
            ("1", "https://m.test/users/ann/statuses/1", "ann", None),
        ),
    ],
    "pinterest Pins": [
        (
            {
                "id": "6",
                "title": "A shelf",
                "description": "Made of oak",
                "link": "https://example.com/shelf",
                "board_owner": {"username": "ann"},
                "created_at": "2026-01-31T09:30:00",
            },
            ("6", "https://www.pinterest.com/pin/6/", "ann", "A shelf\n\nMade of oak"),
        )
    ],
    "stackexchange Questions": [
        (
            {
                "question_id": 11,
                "link": "https://stackoverflow.com/questions/11/why",
                "owner": OWNER,
                "creation_date": WHEN,
                "title": "Why &lt;b&gt;?",
                "body": "<p>I wonder</p>",
            },
            (
                "11",
                "https://stackoverflow.com/questions/11/why",
                "Ann",
                "Why &lt;b&gt;?\n\n<p>I wonder</p>",
            ),
        )
    ],
    "stackexchange Answers": [
        (
            {"answer_id": 12, "owner": OWNER, "creation_date": WHEN, "body": "<p>So</p>"},
            ("12", "https://stackoverflow.com/a/12", "Ann", "<p>So</p>"),
        ),
        # With a filter that asks for the address.
        (
            {"answer_id": 12, "link": "https://stackoverflow.com/questions/11/why/12#12"},
            ("12", "https://stackoverflow.com/questions/11/why/12#12", None, None, None),
        ),
    ],
    "stackexchange Comments": [
        (
            {"comment_id": 13, "post_id": 12, "owner": OWNER, "creation_date": WHEN, "body": "Ah"},
            ("13", None, "Ann", "Ah"),
        ),
        # With a filter that asks for the address.
        (
            {
                "comment_id": 13,
                "link": "https://stackoverflow.com/questions/11/why#comment13_12",
                "owner": OWNER,
                "creation_date": WHEN,
            },
            ("13", "https://stackoverflow.com/questions/11/why#comment13_12", "Ann", None),
        ),
    ],
    "threads Posts": [
        (
            {
                "id": "14",
                "permalink": "https://www.threads.com/@ann/post/D1",
                "username": "ann",
                "timestamp": "2026-01-31T09:30:00+0000",
                "text": "Hello",
            },
            ("14", "https://www.threads.com/@ann/post/D1", "ann", "Hello"),
        )
    ],
    "tumblr Posts": [
        (
            {
                "id": 15,
                "id_string": "15",
                "post_url": "https://ann.tumblr.com/post/15",
                "blog_name": "ann",
                "timestamp": WHEN,
                "type": "blocks",
                "content": [
                    {"type": "text", "text": "One"},
                    {"type": "image", "media": []},
                    {"type": "text", "text": "Two"},
                ],
            },
            ("15", "https://ann.tumblr.com/post/15", "ann", "One\n\nTwo"),
        ),
        # A reblog that adds nothing has nothing to say itself.
        (
            {
                "id_string": "16",
                "blog_name": "ann",
                "timestamp": WHEN,
                "content": [],
                "trail": [{"content": [{"type": "text", "text": "One"}]}],
            },
            ("16", None, "ann", None),
        ),
        # The older format, of a text and of a photo.
        (
            {
                "id": 17,
                "blog_name": "ann",
                "timestamp": WHEN,
                "type": "text",
                "title": "A title",
                "body": "<p>One</p>",
            },
            ("17", None, "ann", "A title\n\n<p>One</p>"),
        ),
        (
            {"id": 18, "blog_name": "ann", "timestamp": WHEN, "type": "photo", "caption": "One"},
            ("18", None, "ann", "One"),
        ),
    ],
    "twitch Videos": [
        (
            {
                "id": "19",
                "url": "https://www.twitch.tv/videos/19",
                "user_login": "ann",
                "user_name": "Ann",
                "created_at": "2026-01-31T09:30:00Z",
                "title": "Chess",
                "description": "",
            },
            ("19", "https://www.twitch.tv/videos/19", "ann", "Chess"),
        )
    ],
    "twitch Clips": [
        (
            {
                "id": "Abc-1",
                "url": "https://clips.twitch.tv/Abc-1",
                "creator_name": "Bob",
                "broadcaster_name": "Ann",
                "created_at": "2026-01-31T09:30:00Z",
                "title": "Mate",
            },
            ("Abc-1", "https://clips.twitch.tv/Abc-1", "Bob", "Mate"),
        )
    ],
    "x Posts": [
        (
            {
                "id": "20",
                "author_id": "7",
                "created_at": "2026-01-31T09:30:00.000Z",
                "text": "a &amp; b",
            },
            ("20", "https://x.com/i/web/status/20", "7", "a &amp; b"),
        ),
        # A long post, with the author_id expansion.
        (
            {
                "id": "21",
                "author_id": "7",
                "created_at": "2026-01-31T09:30:00.000Z",
                "text": "Once upon",
                "note_tweet": {"text": "Once upon a time"},
                "includes": {
                    "users": [{"id": "8", "username": "bob"}, {"id": "7", "username": "ann"}]
                },
            },
            ("21", "https://x.com/i/web/status/21", "ann", "Once upon a time"),
        ),
    ],
    "youtube Videos": [
        ({"id": "v1", "snippet": SNIPPET}, ("v1", WATCH, "Ann", "A title\n\nWhat it shows")),
        ({"id": "v1", "statistics": {}}, ("v1", WATCH, None, None, None)),
    ],
    "youtube SearchResults": [
        (
            {"id": {"kind": "youtube#video", "videoId": "v1"}, "snippet": SNIPPET},
            ("v1", WATCH, "Ann", "A title\n\nWhat it shows"),
        ),
        (
            {"id": {"kind": "youtube#channel", "channelId": "UC1"}, "snippet": SNIPPET},
            ("UC1", "https://www.youtube.com/channel/UC1", "Ann", "A title\n\nWhat it shows"),
        ),
        (
            {"id": {"kind": "youtube#playlist", "playlistId": "PL1"}, "snippet": SNIPPET},
            (
                "PL1",
                "https://www.youtube.com/playlist?list=PL1",
                "Ann",
                "A title\n\nWhat it shows",
            ),
        ),
    ],
    "youtube PlaylistItems": [
        (
            {
                "id": "entry",
                "snippet": {
                    **SNIPPET,
                    "channelTitle": "Whose list it is",
                    "publishedAt": "2026-02-01T00:00:00Z",
                    "videoOwnerChannelTitle": "Ann",
                },
                "contentDetails": {
                    "videoId": "v1",
                    "videoPublishedAt": "2026-01-31T09:30:00Z",
                },
            },
            ("v1", WATCH, "Ann", "A title\n\nWhat it shows"),
        )
    ],
    "youtube CommentThreads": [
        (
            {"id": "Ug1", "snippet": {"videoId": "v1", "topLevelComment": {"snippet": COMMENT}}},
            ("Ug1", f"{WATCH}&lc=Ug1", "@ann", "a & b"),
        )
    ],
    "youtube Comments": [
        (
            {"id": "Ug1.2", "snippet": {**COMMENT, "videoId": "v1"}},
            ("Ug1.2", f"{WATCH}&lc=Ug1.2", "@ann", "a & b"),
        ),
        # Replies that had to be requested do not name the video.
        ({"id": "Ug1.2", "snippet": COMMENT}, ("Ug1.2", None, "@ann", "a & b")),
    ],
}


def classes() -> Iterator[tuple[str, type[Client], type[Query[Any]]]]:
    for name, client in all_platforms().items():
        for cls in vars(sys.modules[client.__module__]).values():
            if (
                inspect.isclass(cls)
                and issubclass(cls, Query)
                and cls.__module__ == client.__module__
                and not cls.__name__.startswith("_")
            ):
                yield f"{name} {cls.__name__}", client, cls


CLASSES = {name: (client, cls) for name, client, cls in classes()}
#: What is no post: accounts, places to post in, and what is on the air at the moment.
OTHERS = {
    "bluesky Feeds",
    "bluesky Lists",
    "bluesky Profiles",
    "facebook Albums",
    "facebook Nodes",
    "facebook Pages",
    "github Orgs",
    "github Repos",
    "github Users",
    "hackernews Users",
    "kick Categories",
    "kick Channels",
    "kick Livestreams",
    "kick Users",
    "mastodon Accounts",
    "mastodon Links",
    "mastodon Tags",
    "pinterest Boards",
    "pinterest Sections",
    "stackexchange Users",
    "threads Profiles",
    "threads Users",
    "tumblr Blogs",
    "twitch Games",
    "twitch Streams",
    "twitch Teams",
    "twitch Users",
    "x Users",
    "youtube Channels",
    "youtube Playlists",
}


def query_of(name: str, items: list[Any]) -> Any:
    client, cls = CLASSES[name]
    query = cls(make(client), Fixed(items))
    if name.startswith("stackexchange "):
        query._site = "stackoverflow"  # ty: ignore[unresolved-attribute]
    return query


def test_every_class_of_a_platform_either_has_common_values_or_is_no_post():
    assert EXAMPLES.keys() | OTHERS == CLASSES.keys()
    assert not EXAMPLES.keys() & OTHERS


@pytest.mark.parametrize("name", EXAMPLES)
def test_the_values_are_the_same_for_every_platform(name, collect):
    items = [item for item, _ in EXAMPLES[name]]
    before = copy.deepcopy(items)
    query = query_of(name, items)
    found = collect(query.common())
    for (_, wanted), values in zip(EXAMPLES[name], found, strict=True):
        id, url, author, text, *when = wanted
        created_at = when[0] if when else "2026-01-31T09:30:00Z"
        assert list(values) == KEYS
        assert values == {
            "platform": name.split()[0],
            "id": id,
            "url": url,
            "author": author,
            "created_at": created_at,
            "text": text,
        }
    # The items stay as they are, and nothing was requested.
    assert collect(query) == before
    assert query._client.stats.requests == 0


ODD: list[Any] = [
    None,
    "",
    "x",
    ".",
    0,
    1.5,
    float("nan"),
    -(10**20),
    True,
    [],
    [None],
    {},
    {"id": {}},
]


def broken(value: Any) -> Iterator[Any]:
    """``value`` with each part of it replaced by each of the odd values, one at a time."""
    yield from ODD
    if isinstance(value, dict):
        for key, inner in value.items():
            yield {name: part for name, part in value.items() if name != key}
            yield from ({**value, key: other} for other in broken(inner))
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            yield from ([*value[:index], other, *value[index + 1 :]] for other in broken(inner))


@pytest.mark.parametrize("name", EXAMPLES)
def test_an_odd_item_never_stops_the_query(name):
    items = [other for item, _ in EXAMPLES[name] for other in broken(item)]
    found = query_of(name, items).common().collect()
    assert len(found) == len(items)
    for values in found:
        assert list(values) == KEYS
        assert values.pop("platform") == name.split()[0]
        for value in values.values():
            assert value is None or (isinstance(value, str) and value.strip())


@pytest.mark.parametrize("name", sorted(OTHERS))
def test_other_classes_are_refused_before_any_request(name):
    query = query_of(name, [{"id": "1"}])
    with pytest.raises(
        ConfigurationError, match=r"^common\(\) is for posts, comments and the like"
    ):
        query.common()


def test_the_error_says_which_steps_have_the_values():
    def said(query: Query[Any]) -> str:
        with pytest.raises(ConfigurationError) as caught:
            query.common()
        return str(caught.value).removeprefix("common() is for posts, comments and the like, ")

    bluesky, github = make(Bluesky), make(GitHub)
    assert said(bluesky.profile("a.example")) == (
        "not for Profiles: add a step such as likes() or posts()"
    )
    assert said(bluesky.list("https://bsky.app/profile/did:plc:a/lists/1")) == (
        "not for Lists: add a step such as posts()"
    )
    # Where no step of the class itself has them, those of the platform do.
    for query in (github.user("ann"), github.repo("o/r").commits(), github.paginate("events")):
        assert said(query) == (
            "which come from these steps: search_issues(), discussions(), issue_comments(), "
            "issues(), pulls() and comments()"
        )
    assert said(make(Kick).channel("ann")) == "which Kick does not have"


def test_common_goes_before_what_changes_the_items():
    posts = query_of("bluesky Posts", [SKY])
    for query in (posts.select("uri"), posts.map(dict).limit(1), posts.common()):
        with pytest.raises(ConfigurationError, match=r"before map\(\) and select\(\)"):
            query.common()
    with pytest.raises(ConfigurationError, match=r"cannot follow map\(\), select\(\) or common"):
        make(Bluesky).profile("did:plc:a").posts().common().with_parent()


def test_what_keeps_the_items_can_come_before_and_after(collect):
    others = [{**SKY, "record": {**SKY["record"], "text": f"{n}"}} for n in range(6)]
    posts = query_of("bluesky Posts", others)
    early = posts.where(lambda post: post["record"]["text"] != "1").limit(4).common()
    assert [post["text"] for post in collect(early)] == ["0", "2", "3", "4"]
    late = posts.common().where(lambda post: post["text"] != "1").limit(2).select("text")
    assert collect(late) == [{"text": "0"}, {"text": "2"}]
    # There are no steps from what common() gives.
    assert type(posts.common()) is Query


def test_the_key_of_the_parent_is_kept(collect):
    client = NoteClient(transport=MockTransport([]))
    notes = client.notes({"id": 1}, {"id": 2})
    found = collect(notes.replies().with_parent("answers").where(bool).common())
    assert [list(values) for values in found] == [[*KEYS, "answers"]] * 4
    assert [(values["id"], values["answers"]) for values in found] == [
        ("1.0", 1),
        ("1.1", 1),
        ("2.0", 2),
        ("2.1", 2),
    ]


@pytest.mark.parametrize("key", KEYS)
def test_the_key_of_the_parent_cannot_be_one_of_the_values(key):
    replies = make(Bluesky).post("at://did:plc:a/app.bsky.feed.post/1").replies()
    with pytest.raises(ConfigurationError, match=f"Choose another key, such as 'parent_{key}'"):
        replies.with_parent(key).common()


def test_a_file_can_be_continued_with_and_without_common(tmp_path):
    def issues(*answers: Any) -> Any:
        return make(GitHub, *answers).repo("o/r").issues().resumable(tmp_path / "progress.json")

    link = {"link": '<https://api.github.com/repositories/1/issues?page=2>; rel="next"'}
    first = json_response([{"id": 1, "title": "One"}, {"id": 2, "title": "Two"}], headers=link)
    iterator = iter(issues(first))
    assert [issue["id"] for issue in itertools.islice(iterator, 2)] == [1, 2]
    iterator.save_checkpoint()
    rest = issues(json_response([{"id": 3, "title": "Three"}])).common()
    assert rest.continuing
    assert [issue["text"] for issue in rest] == ["Three"]
    assert json.loads((tmp_path / "progress.json").read_text())["checkpoint"] == {"done": True}


def test_posts_of_several_platforms_go_into_one_table(tmp_path):
    names = ["bluesky Posts", "hackernews Items", "mastodon Statuses"]
    found = [query_of(name, [EXAMPLES[name][0][0]]).common() for name in names]
    assert write_csv(itertools.chain(*found), tmp_path / "all.csv") == 3
    first, *rows = (tmp_path / "all.csv").read_text().splitlines()
    assert first == ",".join(KEYS)
    assert [row.split(",")[0] for row in rows] == ["bluesky", "hackernews", "mastodon"]


@pytest.mark.parametrize(
    ("site", "host"),
    [
        ("stackoverflow", "stackoverflow.com"),
        ("es.stackoverflow", "es.stackoverflow.com"),
        ("meta.superuser", "meta.superuser.com"),
        ("math", "math.stackexchange.com"),
        ("meta", "meta.stackexchange.com"),
        ("meta.stackexchange", "meta.stackexchange.com"),
        ("math.meta", "math.meta.stackexchange.com"),
        ("mathoverflow", "mathoverflow.net"),
        ("math.stackexchange.com", "math.stackexchange.com"),
        ("StackOverflow.com", "stackoverflow.com"),
        ("mathoverflow.net", "mathoverflow.net"),
        ("meta.stackexchange.com", "meta.stackexchange.com"),
    ],
)
def test_the_address_of_an_answer_is_on_the_site_that_was_asked(site, host):
    answers = {"items": [{"answer_id": 12}], "has_more": False}
    client = make(StackExchange, json_response(answers), json_response(answers))
    [answer] = client.answers([12], site=site).where(bool).common()
    assert answer["url"] == f"https://{host}/a/12"
    [answer] = client.question(11, site=site).answers().common()
    assert answer["url"] == f"https://{host}/a/12"


# -- a platform of one's own ---------------------------------------------------


class Notes(Query[Item]):
    _common = Common(
        id=["key", ("a.b", 0)],
        url=lambda note: f"https://notes.test/{note['key']}",
        author=None,
        created_at="at",
        title="head",
        text="body",
    )

    def replies(self) -> Notes:
        return self._each(
            lambda note: Fixed([{"key": f"{note['id']}.{n}"} for n in range(2)]), Notes
        )


class NoteClient(Client):
    name = "notes"
    base_url = "https://notes.test"

    def notes(self, *items: Any) -> Notes:
        return Notes(self, Fixed(items))

    def tags(self) -> Query[Item]:
        return Query(self, Fixed([{"id": 1}]))


@pytest.mark.parametrize(
    ("at", "created_at"),
    [
        ("2026-01-31T09:30:00Z", "2026-01-31T09:30:00Z"),
        ("2026-01-31T09:30:59.999999Z", "2026-01-31T09:30:59Z"),
        ("2026-01-31T19:30:00+10:00", "2026-01-31T09:30:00Z"),
        ("2026-01-31T09:30:00+0000", "2026-01-31T09:30:00Z"),
        ("2026-01-31 09:30:00", "2026-01-31T09:30:00Z"),
        ("2026-01-31", "2026-01-31T00:00:00Z"),
        (WHEN, "2026-01-31T09:30:00Z"),
        (str(WHEN), "2026-01-31T09:30:00Z"),
        (WHEN + 0.5, "2026-01-31T09:30:00Z"),
        (0, "1970-01-01T00:00:00Z"),
        # What is no time, or could be more than one.
        (1000 * WHEN, None),
        ("yesterday", None),
        ("2026", None),
        ("2026-02-31", None),
        ("", None),
        (None, None),
        (True, None),
        (["2026-01-31"], None),
    ],
)
def test_times_have_one_form(at, created_at):
    [note] = NoteClient(transport=MockTransport([])).notes({"key": "a", "at": at}).common()
    assert note["created_at"] == created_at


@pytest.mark.parametrize(
    ("head", "body", "text"),
    [
        ("Title", "Body", "Title\n\nBody"),
        ("Title", "", "Title"),
        ("Title", None, "Title"),
        (None, "Body", "Body"),
        (" ", " Body\n", " Body\n"),
        ("", "", None),
        (None, None, None),
        (2026, "Body", "2026\n\nBody"),
        ({"rendered": "Title"}, ["Body"], None),
    ],
)
def test_a_title_comes_before_the_text(head, body, text):
    client = NoteClient(transport=MockTransport([]))
    [note] = client.notes({"key": "a", "head": head, "body": body}).common()
    assert note["text"] == text


def test_a_platform_of_ones_own_can_have_common_values():
    client = NoteClient(transport=MockTransport([]))
    empty = dict.fromkeys(KEYS)
    assert client.notes({"key": 7}, {"a.b": [8]}, {}).common().collect() == [
        {**empty, "platform": "notes", "id": "7", "url": "https://notes.test/7"},
        {**empty, "platform": "notes", "id": "8"},
        {**empty, "platform": "notes"},
    ]
    with pytest.raises(
        ConfigurationError, match=r"which come from these steps: notes\(\) and replies\(\)$"
    ):
        client.tags().common()


def test_a_table_has_to_say_where_every_value_is():
    with pytest.raises(TypeError, match="created_at"):
        Common(id="id", url="url", author="author", text="text")  # ty: ignore[missing-argument]
