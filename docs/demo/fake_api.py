"""Made-up answers from YouTube, X, Bluesky, Pinterest, Kick, Mastodon and Hacker News for
the demo, so that nothing that socialreaper asks for goes over the network.

record.py installs this file into the sandbox's Python, with a sitecustomize.py that calls
install(). That replaces the send methods of socialreaper's HTTP transports with answer(),
and makes httpx's own transports refuse to send anything. A request it has no answer for
raises an error.

The channel, accounts, videos, posts, pins, streams, stories, comments and people are
invented, from seeded random generators, so every recording gets the same ones. The one
comment whose id the demo shows is a real one, on the first video on YouTube. X allows
1500 requests for a user's posts in 15 minutes; the first window has 4 requests left and
ends 8 seconds after the first request, so that the demo sees a wait for the rate limit.
The window is kept in a file in /tmp, so that a command that is run again finds it as the
last one left it.
"""

import asyncio
import functools
import json
import math
import random
import re
import string
import tempfile
import time
from datetime import UTC, datetime
from email.utils import formatdate
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

YOUTUBE = "www.googleapis.com"
X = "api.x.com"
BLUESKY = "public.api.bsky.app"
PINTEREST = "api.pinterest.com"
KICK, KICK_ID = "api.kick.com", "id.kick.com"
INSTANCE = "mastodon.example"
HACKER_NEWS = "hacker-news.firebaseio.com"

# Seconds each answer takes, as if it came from the platform's servers.
LATENCY = {YOUTUBE: 0.25, X: 0.45, BLUESKY: 0.15, PINTEREST: 0.2, KICK: 0.15, KICK_ID: 0.15}
DELAY = 0.02
# When the newest of everything was posted: 16 December 2026, 09:00 UTC.
NOW = 1797411600

# The maker whose YouTube channel, X account, Bluesky account and Pinterest boards these are.
CHANNEL = "@ExampleWorkshop"
X_USER = "ExampleWorkshop"
HANDLE = "workshop.example"

# The rate limit on a user's posts on X, and its first window: requests left, and seconds
# from the first request until it ends.
WINDOW, WINDOW_SECONDS = 1500, 900
FIRST_WINDOW = (4, 8.0)
STATE = Path(tempfile.gettempdir()) / "fake-api.json"

VIDEOS = [
    "Restoring a 1970s mechanical calculator",
    "Building a sundial that tells the time to the minute",
    "A pocket synthesizer from a kit, start to finish",
    "Fixing a sticky keyboard switch with a toothpick",
    "My bird feeder camera, one year on",
    "A wooden case for the weather station",
    "Soldering for beginners: five joints to practise",
    "Why my sundial runs fast in November",
    "Turning an old laptop into a photo library",
    "Sharpening chisels on a budget",
    "Rebuilding a hand-cranked pencil sharpener",
    "Workshop tour, winter edition",
]

# The id of the newest video and the first comment on it, which the demo shows. They are real,
# so that the address in the recording isn't by chance that of somebody else's video.
FIRST_VIDEO = "jNQXAC9IVRw"
FIRST_COMMENT = {
    "id": "UgzuC3zzpRZkjc5Qzsd4AaABAg",
    "author": "@SanDiegoZoo",
    "posted": "2020-02-17T18:58:15Z",
    "text": "We're so honored that the first ever YouTube video was filmed here!",
}

# What the maker posts on X and Bluesky. The first three are the newest, in order.
POSTS = [
    "The calculator video is up. Thank you for waiting while I glued the keys back on.",
    "Glued the last key back on the calculator. It adds up again.",
    "The bird feeder camera caught a woodpecker this morning. First one all year.",
    "Spent two hours looking for a 3 mm screw that was in my pocket.",
    "Workshop is finally warm enough to glue things.",
    "Question for the soldering folks: what tip do you reach for first?",
    "Thank you for all the kind comments on the synthesizer video.",
    "Today's job: sorting a jar of springs by size. It is going about as well as you think.",
    "The weather station has been running for a year without a restart.",
    "Sharpened every chisel in the shop. Now to find something to cut.",
    "Filming the workshop tour this weekend, so it is time to tidy up.",
    "A viewer sent photos of their own sundial. It is lovely, and more accurate than mine.",
]

PINS = [
    "Sundial layout for latitude 52",
    "Calculator key caps, before and after",
    "Weather station case, cut list",
    "Bird feeder camera mount",
    "Chisel sharpening angles",
    "Pegboard for small tools",
    "Synthesizer kit wiring",
    "Labels for the spring jars",
]

STREAMS = [
    ("tinbucket", "Restoring a radio from a car boot sale", "Crafting"),
    ("halfadder", "Building an 8-bit computer on breadboards, day 41", "Science & Technology"),
    ("quillmoth", "Calligraphy and quiet music", "Art"),
    ("saltmarsh", "Knitting a jumper, sleeve two", "Crafting"),
    ("loamcat", "Planting out the spring bulbs", "Just Chatting"),
    ("ohm_sweet_ohm", "Fixing your broken gadgets, send them in", "Science & Technology"),
    ("brasswren", "Practising scales on the trumpet", "Music"),
    ("graintable", "Sourdough from start to finish", "Food & Drink"),
    ("ninebit", "Writing a game for a 1980s home computer", "Science & Technology"),
    ("mossandmortar", "Rebuilding a dry stone wall", "Just Chatting"),
    ("kettle_logic", "Puzzle hunt with the chat", "Just Chatting"),
    ("vellum9", "Bookbinding a sketchbook", "Art"),
]
CATEGORIES = {
    "Just Chatting": 15,
    "Music": 4,
    "Art": 21,
    "Science & Technology": 107,
    "Crafting": 1840,
    "Food & Drink": 2231,
}

PEOPLE = [
    "fernwright",
    "kettle_logic",
    "slowbaud",
    "tinbucket",
    "halfadder",
    "quillmoth",
    "dustyrom",
    "lanternfish42",
    "rookery_k",
    "ninebit",
    "parsnip_ops",
    "saltmarsh",
    "tidepool_j",
    "graintable",
    "ohm_sweet_ohm",
    "vellum9",
    "mossandmortar",
    "softserve_dev",
    "umbra_k",
    "pigeonpost",
    "brasswren",
    "loamcat",
    "nightjar_k",
    "cobble_stone",
]

# Front page stories: title, link (None for a text post) and how many comments it has.
STORIES = [
    (
        "Show HN: A pocket synthesizer I built from a kit and a free weekend",
        "https://synth.example/pocket",
        11,
    ),
    ("Writing a tiny Lisp interpreter in 300 lines", "https://lisp-notes.example/tiny", 9),
    ("Restoring a 1970s mechanical calculator", "https://workshop.example/calculator", 6),
    ("Ask HN: What hobby projects got you through the winter?", None, 15),
    ("A visual guide to how hash tables grow", "https://example.com/posts/hash-tables", 7),
    (
        "Building a bird feeder camera with a single-board computer",
        "https://birdcam.example/build",
        8,
    ),
    (
        "Show HN: A terminal app that reminds me to water the houseplants",
        "https://plants.example/cli",
        5,
    ),
    ("Why the humble ring buffer is everywhere", "https://example.org/ring-buffers", 6),
    (
        "Lessons from running a hobby weather station for five years",
        "https://wx.example.net/five-years",
        7,
    ),
    ("An introduction to property-based testing", "https://testing.example/properties", 5),
    ("Teaching kids to program with paper robots", "https://example.com/paper-robots", 6),
    ("Show HN: Knitting patterns as code", "https://yarn.example/patterns", 10),
    ("Fixing a 20-year-old bug in a line editor", "https://example.net/blog/line-editor", 7),
    ("A field guide to time zones for programmers", "https://example.org/time-zones", 13),
    ("Let's build a key-value store from scratch", "https://kv.example/part-1", 6),
    ("What I learned repairing old mechanical keyboards", "https://keys.example/repairs", 5),
    ("Ask HN: How do you organise your notes?", None, 12),
    (
        "Making espresso at home with a lever machine and too much data",
        "https://crema.example/log",
        6,
    ),
    ("Mapping every tree on my street with a phone", "https://trees.example.org/street", 5),
    ("Show HN: A board game about scheduling trains", "https://example.com/train-game", 7),
    ("Understanding floating point with a slide rule", "https://example.net/slide-rule", 4),
    ("Writing a ray tracer over the holidays", "https://rays.example/holidays", 6),
    ("A gentle introduction to parser combinators", "https://example.org/parsers", 5),
    ("Building a sundial that tells the time to the minute", "https://sundial.example/build", 5),
    ("How an 8-bit home computer drew its sprites", "https://retro.example/sprites", 7),
    ("Show HN: A crossword generator that makes themed puzzles", "https://crossword.example", 6),
    ("Notes on writing documentation that people read", "https://example.com/docs-notes", 7),
    ("The maths of a bicycle that steers itself", "https://example.org/bicycles", 5),
    ("Ask HN: What's your favourite small tool?", None, 9),
    ("Self-hosting a family photo library on an old laptop", "https://photos.example/setup", 6),
]

ASK_TEXT = [
    "Curious what everyone has been building in their spare time.",
    "I keep starting over with a new system every year. What has stuck for you?",
    "The kind you reach for every day without thinking about it.",
]

REMARKS = [
    "I did something similar last winter, and the hardest part was the enclosure, not the code.",
    "This is the kind of post I come here for. Thanks for writing it up.",
    "Is the source available anywhere? I'd like to try this on my own setup.",
    "We used the same trick at work and it cut our build times in half.",
    "The diagrams make this much easier to follow.",
    "Small nitpick: the second example has an off-by-one in the loop.",
    "My kids and I built one of these from the instructions. It took a weekend and a lot of glue.",
    "How did you handle power? Batteries never last as long as I hope.",
    "I have been doing this by hand for years and never thought to automate it.",
    "The part about testing against old data was new to me.",
    "There's a lovely book on exactly this, though it's long out of print.",
    "Plain text has outlived every tool I've used to edit it.",
    "I got stuck at the same step. Glad it's not just me.",
    "Bookmarked. I'll try it this weekend.",
    "One thing I'd add: write the tests before you refactor, not after.",
    "This reminds me of a project from my first job, in the best way.",
    "Has anyone tried this on a smaller board? I wonder about the memory use.",
    "The numbers look good, but I'd like to see how it does with a cold cache.",
    "I love that this started as a weekend hack.",
    "You can get most of the way there with a spreadsheet, honestly.",
    "Seconding this. It changed how I think about the problem.",
    "Does it still work if the clock drifts? Mine loses a minute a week.",
    "The second half is where it gets interesting.",
    "I'd pay for a kit of this.",
]

POSTERS = [
    ("fern", "Fern", "social.example"),
    ("kettlelogic", "Kettle Logic", "mastodon.example"),
    ("slowbaud", "slow baud", "harbour.example"),
    ("tinbucket", "Tin Bucket", "mastodon.example"),
    ("halfadder", "Half Adder", "pinecone.example"),
    ("quillmoth", "Quill Moth", "social.example"),
    ("lanternfish", "Lanternfish", "mastodon.example"),
    ("rookery", "Rookery", "harbour.example"),
    ("ninebit", "ninebit", "mastodon.example"),
    ("saltmarsh", "Saltmarsh", "toot.example"),
    ("tidepool", "Tidepool", "mastodon.example"),
    ("graintable", "Grain Table", "social.example"),
    ("brasswren", "Brass Wren", "pinecone.example"),
    ("loamcat", "Loam Cat", "toot.example"),
    ("nightjar", "Nightjar", "mastodon.example"),
    ("cobblestone", "Cobble Stone", "harbour.example"),
]

TOOTS = [
    "Finally got my plant watering script running on the balcony. Ten lines and a relay.",
    "Spent the evening turning a messy notebook into a proper package. Feels good.",
    "Today I learned that you can unpack straight into a for loop's target. Small joys.",
    "Our local user group meets on Thursday. Beginners very welcome, there will be cake.",
    "Rewrote my weather station's logger with asyncio and it stopped dropping readings.",
    "Teaching my niece to make a tiny text adventure. She has already added a dragon.",
    "Type hints caught a bug in my budget tracker before it cost me anything.",
    "Small tip: a dataclass with frozen=True makes a nice dictionary key.",
    "Made a script that renames my scanned recipes by the dish name. Took an hour, saves a week.",
    "The new REPL's colours are a delight. I didn't know I wanted them.",
    "Wrote up how I test code that talks to an API without ever calling it.",
    "My bird feeder camera now posts a picture of each new visitor. Mostly pigeons.",
    "Profiling showed the slow part was printing, not the maths. Every time.",
    "Packaging a library for the first time. The docs got me there in an afternoon.",
    "Weekend project: a tiny web page that shows when the next bus comes.",
    "Pair programmed with a friend who has never coded. We made a dice roller and laughed a lot.",
    "Plotting a year of my running data. I am slower in August, as it turns out.",
    "Finished the first chapter of the book club's book on algorithms. Recursion week next.",
]
TAGS = ["python", "programming", "learning", "opensource", "hobby", "teaching", "maker"]


def install():
    """Answers socialreaper's requests from here, and makes any that get past fail."""
    import httpx

    from socialreaper import transport

    def send(self, request):
        time.sleep(LATENCY.get(urlsplit(request.url).netloc, DELAY))
        return answer(request)

    async def asend(self, request):
        await asyncio.sleep(LATENCY.get(urlsplit(request.url).netloc, DELAY))
        return answer(request)

    def refuse(self, request):
        raise RuntimeError(f"the demo tried to send a real request: {request.url}")

    async def refuse_async(self, request):
        refuse(self, request)

    transport.HttpxTransport.send = send
    transport.AsyncHttpxTransport.asend = asend
    httpx.HTTPTransport.handle_request = refuse
    httpx.AsyncHTTPTransport.handle_async_request = refuse_async


def answer(request):
    """The response to one request."""
    parts = urlsplit(request.url)
    params = dict(parse_qsl(parts.query)) | dict(request.params)
    host, path = parts.netloc, parts.path
    found = None
    if host == YOUTUBE and (m := re.fullmatch(r"/youtube/v3/(\w+)", path)):
        found = youtube(m.group(1), params)
    elif host == X and (m := re.fullmatch(r"/2/users/(?:by/username/)?(\w+)(/tweets)?", path)):
        found = x(m.group(1), bool(m.group(2)), params)
    elif host == BLUESKY and (m := re.fullmatch(r"/xrpc/([\w.]+)", path)):
        found = bluesky(m.group(1), params)
    elif host == PINTEREST and path == "/v5/pins":
        found = pinterest(params)
    elif host == KICK_ID and path == "/oauth/token":
        found = respond({"access_token": token(random.Random(KICK), 40), "expires_in": 5184000})
    elif host == KICK and path == "/public/v2/livestreams":
        found = kick(params)
    elif host == INSTANCE and (m := re.fullmatch(r"/api/v1/timelines/tag/(\w+)", path)):
        found = mastodon(m.group(1), params)
    elif host == HACKER_NEWS and re.fullmatch(r"/v0/(top|new|best)stories\.json", path):
        found = respond([story["id"] for story in hn_data()[0]])
    elif host == HACKER_NEWS and (m := re.fullmatch(r"/v0/item/(\d+)\.json", path)):
        found = respond(hn_data()[1].get(int(m.group(1))))
    if found is None:
        raise RuntimeError(f"the demo's fake API has no answer for {request.method} {request.url}")
    return found


def respond(body, status=200, headers=None):
    from socialreaper.testing import json_response

    return json_response(body, status, headers)


def token(rng, length, alphabet=string.ascii_letters + string.digits):
    return "".join(rng.choice(alphabet) for _ in range(length))


def iso(t, timespec="seconds"):
    return datetime.fromtimestamp(t, UTC).isoformat(timespec=timespec).replace("+00:00", "Z")


# -- YouTube -------------------------------------------------------------------------


@functools.cache
def channel():
    """The channel and its videos, newest first."""
    rng = random.Random(CHANNEL)
    channel_id = token(rng, 22, string.ascii_letters + string.digits + "-_")
    found = {
        "kind": "youtube#channel",
        "id": f"UC{channel_id}",
        "snippet": {
            "title": "Example Workshop",
            "description": "Fixing, building and restoring small machines.",
            "customUrl": CHANNEL.lower(),
            "publishedAt": iso(NOW - 2900 * 86400),
        },
        "contentDetails": {"relatedPlaylists": {"likes": "", "uploads": f"UU{channel_id}"}},
        "statistics": {"viewCount": "4810233", "subscriberCount": "38200", "videoCount": "12"},
    }
    videos = []
    posted = NOW - 2 * 86400
    for title in VIDEOS:
        posted -= rng.randint(6, 16) * 86400
        minutes, seconds = rng.randint(6, 31), rng.randint(0, 59)
        views = rng.randint(8000, 160000)
        videos.append(
            {
                "kind": "youtube#video",
                "id": token(rng, 11, string.ascii_letters + string.digits + "-_"),
                "snippet": {
                    "publishedAt": iso(posted),
                    "channelId": found["id"],
                    "title": title,
                    "description": f"{title}. Parts list and notes at https://workshop.example",
                    "channelTitle": "Example Workshop",
                    "categoryId": "26",
                    "liveBroadcastContent": "none",
                    "defaultAudioLanguage": "en",
                },
                "contentDetails": {"duration": f"PT{minutes}M{seconds}S", "definition": "hd"},
                "statistics": {
                    "viewCount": str(views),
                    "likeCount": str(views // rng.randint(20, 40)),
                    "favoriteCount": "0",
                    "commentCount": str(rng.randint(15, 70)),
                },
                "status": {"privacyStatus": "public", "embeddable": True},
            }
        )
    videos[0]["id"] = FIRST_VIDEO
    return found, videos


@functools.cache
def video_comments(video_id):
    """The comment threads on a video, newest first after the real one."""
    rng = random.Random(video_id)
    video = next(v for v in channel()[1] if v["id"] == video_id)
    posted = NOW
    threads = []
    for _ in range(int(video["statistics"]["commentCount"])):
        posted -= rng.randint(600, 86400)
        said = rng.choice(REMARKS)
        comment = {
            "kind": "youtube#comment",
            "id": token(rng, 26, string.ascii_letters + string.digits + "-_"),
            "snippet": {
                "channelId": video["snippet"]["channelId"],
                "videoId": video_id,
                "textDisplay": said.replace("'", "&#39;"),
                "textOriginal": said,
                "authorDisplayName": f"@{rng.choice(PEOPLE)}",
                "likeCount": rng.choice([0, 0, 1, 2, 5, 12]),
                "publishedAt": iso(posted),
                "updatedAt": iso(posted),
            },
        }
        snippet = {"channelId": comment["snippet"]["channelId"], "videoId": video_id}
        snippet |= {"topLevelComment": comment, "totalReplyCount": 0, "isPublic": True}
        threads.append({"kind": "youtube#commentThread", "id": comment["id"], "snippet": snippet})
    if video_id == FIRST_VIDEO:
        thread = threads[0]
        comment = thread["snippet"]["topLevelComment"]
        thread["id"] = comment["id"] = FIRST_COMMENT["id"]
        comment["snippet"] |= {
            "textDisplay": FIRST_COMMENT["text"].replace("'", "&#39;"),
            "textOriginal": FIRST_COMMENT["text"],
            "authorDisplayName": FIRST_COMMENT["author"],
            "publishedAt": FIRST_COMMENT["posted"],
            "updatedAt": FIRST_COMMENT["posted"],
        }
    return threads


def youtube(endpoint, params):
    """A response from the YouTube Data API."""
    found, videos = channel()
    if endpoint == "channels":
        wanted = params.get("forHandle", "").lower() == CHANNEL.lower()
        wanted = wanted or params.get("id") == found["id"]
        return respond({"kind": "youtube#channelListResponse", "items": [found] * wanted})
    uploads = found["contentDetails"]["relatedPlaylists"]["uploads"]
    if endpoint == "playlistItems" and params.get("playlistId") == uploads:
        items = [
            {
                "kind": "youtube#playlistItem",
                "snippet": video["snippet"] | {"resourceId": {"videoId": video["id"]}},
                "contentDetails": {"videoId": video["id"]},
                "status": video["status"],
            }
            for video in videos
        ]
        return respond(youtube_page(items, params))
    if endpoint == "videos":
        ids = params.get("id", "").split(",")
        return respond({"items": [video for video in videos if video["id"] in ids]})
    if endpoint == "commentThreads":
        return respond(youtube_page(video_comments(params["videoId"]), params))
    return None


def youtube_page(items, params):
    """One page of a YouTube list, with a token for the next if there is one."""
    start = int(params.get("pageToken", "0"))
    size = int(params.get("maxResults", "5"))
    body = {"items": items[start : start + size]}
    body["pageInfo"] = {"totalResults": len(items), "resultsPerPage": size}
    if start + size < len(items):
        body["nextPageToken"] = str(start + size)
    return body


# -- X -------------------------------------------------------------------------------


def snowflake(t, rng):
    """An X id for something made at `t`: milliseconds since 2010, shifted left 22 bits."""
    return str((t * 1000 + rng.randint(0, 999) - 1288834974657) << 22 | rng.getrandbits(22))


@functools.cache
def x_account():
    """The account and its posts, newest first."""
    rng = random.Random(X_USER)
    user = {
        "id": snowflake(NOW - 1400 * 86400, rng),
        "name": "Example Workshop",
        "username": X_USER,
        "created_at": iso(NOW - 1400 * 86400, "milliseconds"),
        "description": "Fixing, building and restoring small machines. Videos on Thursdays.",
        "protected": False,
        "public_metrics": {"followers_count": 9140, "following_count": 402, "tweet_count": 3105},
    }
    posts = []
    posted = NOW - 1800
    for n in range(3000):
        posted -= rng.randint(1800, 30000)
        post_id = snowflake(posted, rng)
        likes = rng.randint(3, 400)
        post = {
            "id": post_id,
            "text": POSTS[n] if n < 3 else rng.choice(POSTS),
            "created_at": iso(posted, "milliseconds"),
            "author_id": user["id"],
            "conversation_id": post_id,
            "lang": "en",
            "public_metrics": {
                "retweet_count": likes // rng.randint(5, 12),
                "reply_count": likes // rng.randint(8, 20),
                "like_count": likes,
                "quote_count": rng.choice([0, 0, 1, 2]),
                "bookmark_count": likes // rng.randint(10, 30),
                "impression_count": likes * rng.randint(40, 90),
            },
            "edit_history_tweet_ids": [post_id],
        }
        posts.append(post)
    return user, posts


def x(user, timeline, params):
    """A response from X's API v2."""
    found, posts = x_account()
    if user not in (X_USER, found["id"]):
        return None
    if not timeline:
        headers = {"x-rate-limit-limit": "300", "x-rate-limit-remaining": "299"}
        headers["x-rate-limit-reset"] = str(int(time.time()) + 900)
        return respond({"data": found}, headers=headers)
    headers, throttled = x_rate_limit()
    if throttled:
        problem = {"title": "Too Many Requests", "detail": "Too Many Requests", "status": 429}
        return respond(problem, 429, headers)
    if "pagination_token" in params:
        oldest = int(params["pagination_token"], 36)
        posts = [post for post in posts if int(post["id"]) < oldest]
    page = posts[: int(params.get("max_results", "10"))]
    meta = {"result_count": len(page), "newest_id": page[0]["id"], "oldest_id": page[-1]["id"]}
    if len(page) < len(posts):
        meta["next_token"] = base36(int(page[-1]["id"]))
    return respond({"data": page, "meta": meta}, headers=headers)


def base36(n):
    digits = ""
    while n:
        n, digit = divmod(n, 36)
        digits = (string.digits + string.ascii_lowercase)[digit] + digits
    return digits


def x_rate_limit():
    """The rate-limit headers for one more request, and whether it is one too many."""
    now = time.time()
    # X says when a window ends in whole seconds.
    state = {"remaining": FIRST_WINDOW[0], "reset": math.ceil(now + FIRST_WINDOW[1])}
    if STATE.exists():
        state = json.loads(STATE.read_text())
    if now >= state["reset"]:
        state = {"remaining": WINDOW, "reset": math.ceil(now + WINDOW_SECONDS)}
    throttled = state["remaining"] <= 0
    state["remaining"] = max(0, state["remaining"] - 1)
    STATE.write_text(json.dumps(state))
    headers = {
        "x-rate-limit-limit": str(WINDOW),
        "x-rate-limit-remaining": str(state["remaining"]),
        "x-rate-limit-reset": str(state["reset"]),
    }
    return headers, throttled


# -- Bluesky -------------------------------------------------------------------------


@functools.cache
def bluesky_account():
    """The account's profile and its posts, newest first."""
    rng = random.Random(HANDLE)
    base32 = "abcdefghijklmnopqrstuvwxyz234567"
    did = "did:plc:" + token(rng, 24, base32)
    author = {"did": did, "handle": HANDLE, "displayName": "Example Workshop"}
    profile = author | {
        "description": "Fixing, building and restoring small machines. Videos on Thursdays.",
        "followersCount": 5120,
        "followsCount": 311,
        "postsCount": 2380,
    }
    feed = []
    posted = NOW - 3600
    for n in range(400):
        posted -= rng.randint(1800, 40000)
        post = {
            "uri": f"at://{did}/app.bsky.feed.post/3m{token(rng, 11, base32)}",
            "cid": "bafyrei" + token(rng, 52, base32),
            "author": author,
            "record": {
                "$type": "app.bsky.feed.post",
                "createdAt": iso(posted, "milliseconds"),
                "langs": ["en"],
                "text": POSTS[n] if n < 3 else rng.choice(POSTS),
            },
            "replyCount": rng.choice([0, 1, 2, 4, 9]),
            "repostCount": rng.choice([0, 1, 3, 6]),
            "likeCount": rng.randint(4, 240),
            "quoteCount": rng.choice([0, 0, 1]),
            "indexedAt": iso(posted, "milliseconds"),
            "labels": [],
        }
        feed.append({"post": post})
    return profile, feed


def bluesky(method, params):
    """A response from Bluesky's public API."""
    profile, feed = bluesky_account()
    if params.get("actor") not in (HANDLE, profile["did"]):
        return None
    headers = {"ratelimit-limit": "3000", "ratelimit-remaining": "2987"}
    headers |= {"ratelimit-reset": str(int(time.time()) + 240), "ratelimit-policy": "3000;w=300"}
    if method == "app.bsky.actor.getProfile":
        return respond(profile, headers=headers)
    if method == "app.bsky.feed.getAuthorFeed":
        if "cursor" in params:
            feed = [item for item in feed if item["post"]["indexedAt"] < params["cursor"]]
        page = feed[: int(params.get("limit", "50"))]
        body = {"feed": page}
        if len(page) < len(feed):
            body["cursor"] = page[-1]["post"]["indexedAt"]
        return respond(body, headers=headers)
    return None


# -- Pinterest -----------------------------------------------------------------------


@functools.cache
def pins():
    """The maker's pins, newest first."""
    rng = random.Random("pinterest")
    boards = [str(rng.randint(10**17, 10**18)) for _ in range(4)]
    posted = NOW - 7200
    made = []
    for n in range(64):
        posted -= rng.randint(3600, 5 * 86400)
        title = PINS[n % len(PINS)]
        slug = re.sub(r"\W+", "-", title.lower()).strip("-")
        made.append(
            {
                "id": str(rng.randint(10**17, 10**18)),
                "created_at": iso(posted),
                "link": f"https://workshop.example/notes/{slug}",
                "title": title,
                "description": f"{title}, from the workshop.",
                "alt_text": None,
                "board_id": rng.choice(boards),
                "board_section_id": None,
                "board_owner": {"username": "exampleworkshop"},
                "creative_type": "REGULAR",
                "dominant_color": rng.choice(["#8a6d4b", "#c9b79c", "#3f4a3c", "#6b7b8c"]),
                "is_owner": True,
                "is_standard": True,
                "has_been_promoted": False,
                "media": {"media_type": "image"},
                "note": "",
                "parent_pin_id": None,
            }
        )
    return made


def pinterest(params):
    """A response from Pinterest's API v5."""
    start = int(params.get("bookmark", "0"))
    size = int(params.get("page_size", "25"))
    found = pins()
    bookmark = str(start + size) if start + size < len(found) else None
    headers = {"x-ratelimit-limit": "100, 100;w=1, 1000;w=60", "x-ratelimit-remaining": "998"}
    headers["x-ratelimit-reset"] = "47"
    return respond({"items": found[start : start + size], "bookmark": bookmark}, headers=headers)


# -- Kick ----------------------------------------------------------------------------


def kick(params):
    """A response from Kick's public API: the livestreams on air, longest-running first."""
    rng = random.Random("kick")
    streams = []
    started = NOW - 9 * 3600
    for slug, title, category in STREAMS:
        started += rng.randint(600, 2400)
        user_id = rng.randint(10**6, 9 * 10**7)
        streams.append(
            {
                "broadcaster_user_id": user_id,
                "channel_id": user_id - rng.randint(1000, 90000),
                "slug": slug.replace("_", "-"),
                "stream_title": title,
                "language": "en",
                "has_mature_content": False,
                "viewer_count": rng.randint(12, 900),
                "thumbnail": f"https://images.example/streams/{slug}/480.webp",
                "started_at": iso(started),
                "category": {"id": CATEGORIES[category], "name": category},
            }
        )
    page = streams[: int(params.get("limit", "25"))]
    return respond({"data": page, "message": "OK", "pagination": {"next_cursor": ""}})


# -- Mastodon ------------------------------------------------------------------------


@functools.cache
def accounts():
    """The people who post on the instance and the servers near it."""
    rng = random.Random(300)
    made = []
    for n, (username, name, host) in enumerate(POSTERS):
        made.append(
            {
                "id": str(109348000000000000 + n * 104729 * 65536),
                "username": username,
                "acct": username if host == INSTANCE else f"{username}@{host}",
                "display_name": name,
                "locked": False,
                "bot": False,
                "created_at": iso(NOW - rng.randint(200, 1500) * 86400, "milliseconds"),
                "note": "<p>Makes small things with code.</p>",
                "url": f"https://{host}/@{username}",
                "followers_count": rng.randint(40, 2400),
                "following_count": rng.randint(30, 600),
                "statuses_count": rng.randint(200, 9000),
            }
        )
    return made


@functools.cache
def statuses(tag):
    """The posts with a hashtag, newest first."""
    rng = random.Random(f"mastodon-{tag}")
    posted = NOW
    made = []
    for _ in range(600):
        posted -= rng.randint(40, 300)
        account = rng.choice(accounts())
        # Mastodon's ids are the time in milliseconds, shifted left 16 bits, and a sequence.
        status_id = str((posted * 1000 + rng.randint(0, 999)) << 16 | rng.getrandbits(16))
        host = urlsplit(account["url"]).netloc
        tags = [tag, *rng.sample([t for t in TAGS if t != tag], rng.choice([0, 1, 1, 2]))]
        links = " ".join(
            f'<a href="https://{INSTANCE}/tags/{t}" class="mention hashtag" rel="tag">'
            f"#<span>{t}</span></a>"
            for t in tags
        )
        made.append(
            {
                "id": status_id,
                "created_at": iso(posted, "milliseconds"),
                "in_reply_to_id": None,
                "in_reply_to_account_id": None,
                "sensitive": False,
                "spoiler_text": "",
                "visibility": "public",
                "language": "en",
                "uri": f"https://{host}/users/{account['username']}/statuses/{status_id}",
                "url": f"https://{host}/@{account['username']}/{status_id}",
                "replies_count": rng.choice([0, 0, 0, 1, 2, 3]),
                "reblogs_count": rng.choice([0, 0, 1, 2, 4, 9]),
                "favourites_count": rng.choice([0, 1, 3, 5, 8, 13, 21]),
                "edited_at": None,
                "content": f"<p>{rng.choice(TOOTS)}</p><p>{links}</p>",
                "reblog": None,
                "account": account,
                "media_attachments": [],
                "mentions": [],
                "tags": [{"name": t, "url": f"https://{INSTANCE}/tags/{t}"} for t in tags],
                "emojis": [],
                "card": None,
                "poll": None,
            }
        )
    return made


def mastodon(tag, params):
    """A page of a hashtag's timeline, with its rate limit and links to the pages either side."""
    found = statuses(tag.lower())
    if "max_id" in params:
        found = [s for s in found if int(s["id"]) < int(params["max_id"])]
    limit = params.get("limit", "20")
    page = found[: min(int(limit), 40)]
    now = time.time()
    headers = {"date": formatdate(now, usegmt=True), "x-ratelimit-limit": "300"}
    headers |= {"x-ratelimit-remaining": "297", "x-ratelimit-reset": iso(now + 240, "milliseconds")}
    if page:
        base = f"https://{INSTANCE}/api/v1/timelines/tag/{tag}"
        older = urlencode({"limit": limit, "max_id": page[-1]["id"]})
        newer = urlencode({"limit": limit, "min_id": page[0]["id"]})
        headers["link"] = f'<{base}?{older}>; rel="next", <{base}?{newer}>; rel="prev"'
    return respond(page, headers=headers)


# -- Hacker News ---------------------------------------------------------------------


def hn_id(t, items):
    """An id for an item posted at `t`: ids grow with time, as Hacker News's do."""
    n = 46200000 + (t - NOW + 86400) // 6
    while n in items:
        n += 1
    return n


@functools.cache
def hn_data():
    """The front page's stories, in order, and every item by id."""
    rng = random.Random(46213050)
    stories, items = [], {}
    for rank, (title, url, count) in enumerate(STORIES):
        posted = NOW - rng.randint(1800, 50400)
        story = {"by": rng.choice(PEOPLE), "descendants": count, "id": hn_id(posted, items)}
        story |= {"kids": [], "score": 430 - rank * 11 + rng.randint(-4, 4), "time": posted}
        if url is None:
            story["text"] = ASK_TEXT[rank % len(ASK_TEXT)]
        story |= {"title": title, "type": "story"}
        if url is not None:
            story["url"] = url
        items[story["id"]] = story
        stories.append(story)
        # The comments, each a reply to the story or to an earlier comment.
        tree = [story]
        t = posted
        for n in range(count):
            t += rng.randint(30, (NOW - posted) // (count + 1))
            parent = story if n < 2 or rng.random() < 0.4 else rng.choice(tree[1:])
            said = rng.sample(REMARKS, rng.choice([1, 1, 2]))
            comment = {
                "by": rng.choice(PEOPLE),
                "id": hn_id(t, items),
                "kids": [],
                "parent": parent["id"],
                "text": "<p>".join(said).replace("'", "&#x27;"),
                "time": t,
                "type": "comment",
            }
            parent["kids"].insert(rng.randint(0, len(parent["kids"])), comment["id"])
            items[comment["id"]] = comment
            tree.append(comment)
        for item in tree[1:]:
            if not item["kids"]:
                del item["kids"]
    return stories, items
