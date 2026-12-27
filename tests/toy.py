"""A small made-up API and a client for it, for testing the shared core."""

from __future__ import annotations

from typing import Any, Unpack

from socialreaper import Client, ClientOptions, Item, Query, Request, Response
from socialreaper.auth import BearerAuth
from socialreaper.query import Limited, Page, Paged, Skippable
from socialreaper.ratelimit import RateLimit
from socialreaper.testing import MockTransport, instant, json_response
from socialreaper.transport import TransportError


class ToyServer:
    """Serves ``/posts`` and ``/posts/{id}/comments`` with cursor pagination, and ``/posts/{id}``.

    ``failures`` is a queue of things to answer with before real data: a
    status code, a ``(status, headers)`` pair, or a ``TransportError``.
    ``broken`` holds post ids whose comments always answer 404.
    """

    def __init__(self, posts: int = 5, comments: int = 3, page_size: int = 2) -> None:
        self.posts = [{"id": f"p{n}", "title": f"Post {n}"} for n in range(posts)]
        self.comments = {
            post["id"]: [{"id": f"{post['id']}c{n}", "post": post["id"]} for n in range(comments)]
            for post in self.posts
        }
        self.page_size = page_size
        self.failures: list[Any] = []
        self.broken: set[str] = set()
        self.paths: list[str] = []

    def __call__(self, request: Request) -> Response | TransportError:
        path = request.url.removeprefix("https://toy.test/api")
        self.paths.append(path)
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, TransportError):
                return failure
            status, headers = failure if isinstance(failure, tuple) else (failure, {})
            return json_response({"error": {"message": f"failed with {status}"}}, status, headers)
        if request.headers.get("Authorization") != "Bearer good-token":
            return json_response({"error": {"message": "bad token", "code": "auth"}}, 401)
        if path == "/posts":
            return self._page(self.posts, request)
        if path.startswith("/posts/") and path.endswith("/comments"):
            post = path.split("/")[2]
            if post in self.broken or post not in self.comments:
                return json_response({"error": {"message": "no such post"}}, 404)
            return self._page(self.comments[post], request)
        for post in self.posts:
            if path == f"/posts/{post['id']}":
                return json_response(post)
        return json_response({"error": {"message": "no such route"}}, 404)

    def _page(self, items: list[Item], request: Request) -> Response:
        start = int(str(request.params.get("cursor", 0)))
        end = start + self.page_size
        body: dict[str, Any] = {"items": items[start:end]}
        if end < len(items):
            body["next"] = end
        return json_response(body)


class Posts(Query[Item]):
    def comments(self, *, limit: int | None = None) -> Query[Item]:
        client = self._client
        return self._each(
            lambda post: Limited(
                Paged(Request.get(f"posts/{post['id']}/comments"), client._page), limit
            ),
            Query,
        )


class Toy(Client):
    name = "toy"
    title = "Toy"
    base_url = "https://toy.test/api"
    env = ("token", "region")

    def __init__(
        self, token: str = "good-token", region: str | None = None, **options: Unpack[ClientOptions]
    ) -> None:
        super().__init__(BearerAuth(token), **options)
        self.region = region

    def _page(self, response: Response) -> Page[Item]:
        body = response.json()
        cursor = body.get("next")
        following = response.request.with_params(cursor=cursor) if cursor is not None else None
        return Page(body["items"], following)

    def _rate_limit(self, response: Response) -> RateLimit | None:
        remaining = response.headers.get("x-remaining")
        if remaining is None:
            return None
        return RateLimit(int(remaining), self._until(response.headers.get("x-reset")))

    def posts(self, *, limit: int | None = None) -> Posts:
        return Posts(self, Limited(Paged(Request.get("posts"), self._page), limit))


class OnePost:
    """Adds a query that starts from one post, which may be missing, to a toy client."""

    def post(self: Any, id: str, /) -> Posts:
        """One post."""
        request = Request.get(f"posts/{id}")
        return Posts(self, Skippable(Paged(request, lambda response: Page([response.json()]))))


def toy(server: ToyServer | None = None, **options: Any) -> tuple[Toy, ToyServer, Any]:
    """A client on a mock transport, with waits made instant.

    Returns the client, its server and the fake clock.
    """
    server = server or ToyServer()
    client = Toy(transport=MockTransport(server), **options)
    clock = instant(client)
    return client, server, clock
