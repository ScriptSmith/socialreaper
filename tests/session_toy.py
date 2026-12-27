"""A made-up service whose API uses a cookie session, and a client for it.

The client is written the way a platform outside socialreaper would be,
using only the extension points that the documentation names: if a change to
the core means editing this file, the change breaks those extension points.

The service starts a session from its home page, through a redirect, and
names its operations with ids that it changes from time to time, which the
client reads from the site's script.
"""

from __future__ import annotations

import json
import re
from collections.abc import Generator
from typing import Any, Unpack

from socialreaper import (
    ApiError,
    BlockedError,
    Client,
    ClientOptions,
    FatalApiError,
    Item,
    Query,
    Request,
    Response,
    SchemaError,
)
from socialreaper.auth import CookieAuth
from socialreaper.http import Effect
from socialreaper.query import Fixed, Limited, Node, Page, Paged
from socialreaper.testing import json_response
from socialreaper.transport import TransportError

SITE = "https://app.test"
API = "https://api.app.test"


class SessionServer:
    """Serves the site, its script and its API.

    ``operations`` maps operation names to the ids the API accepts today.
    ``rotate_every`` replaces the ``csrf`` cookie after that many API calls.
    ``blocked`` answers every API call with a challenge page, and
    ``shapeless`` answers with a body that lacks its cursor.
    """

    def __init__(self, posts: int = 5, page_size: int = 2) -> None:
        self.operations = {"UserPosts": "aaa111"}
        self.posts = {
            user: [{"id": f"{user}-{n}", "user": user} for n in range(posts)]
            for user in ("u1", "u2")
        }
        self.page_size = page_size
        self.rotate_every: int | None = None
        self.blocked = False
        self.shapeless = False
        self.sessions = 0
        self.calls = 0
        self.csrf = "csrf-0000"
        self.requests: list[Request] = []

    def __call__(self, request: Request) -> Response | TransportError:
        self.requests.append(request)
        url = request.url
        if url == f"{SITE}/":
            return json_response(
                text="", status=302, headers=[("Location", "/home"), ("Set-Cookie", "seen=1")]
            )
        if url == f"{SITE}/home":
            if "seen=1" not in request.headers.get("Cookie", ""):
                return json_response(text="no cookie from the redirect", status=400)
            self.sessions += 1
            return json_response(
                text='<script src="https://static.app.test/main.js"></script>',
                headers=[
                    ("Set-Cookie", f"sid=session-{self.sessions:04d}; Domain=app.test; HttpOnly"),
                    ("Set-Cookie", "theme=dark; Path=/"),
                    ("Set-Cookie", f"csrf={self.csrf}; Domain=app.test; Path=/"),
                    ("Set-Cookie", "seen=; Max-Age=0"),
                ],
            )
        if url == "https://static.app.test/main.js":
            found = ",".join(
                f'{{queryId:"{op_id}",operationName:"{name}"}}'
                for name, op_id in self.operations.items()
            )
            return json_response(text=f"var operations=[{found}];")
        if url.startswith(f"{API}/graphql/"):
            return self._graphql(request)
        return json_response({"error": {"message": "no such route"}}, 404)

    def _graphql(self, request: Request) -> Response:
        cookies = dict(
            part.strip().split("=", 1)
            for part in request.headers.get("Cookie", "").split(";")
            if "=" in part
        )
        if not cookies.get("sid", "").startswith("session-") or "seen" in cookies:
            return json_response({"error": {"message": "log in first"}}, 401)
        if request.headers.get("x-csrf-token") != self.csrf or cookies.get("csrf") != self.csrf:
            return json_response({"error": {"message": "bad csrf token"}}, 401)
        if self.blocked:
            return json_response(text="<html>are you a person?</html>", status=403)
        _, _, op_id, name = request.url.removeprefix(API).split("/")
        if self.operations.get(name) != op_id:
            return json_response({"errors": [{"message": "no such operation"}]}, 404)
        self.calls += 1
        headers = []
        if self.rotate_every and self.calls % self.rotate_every == 0:
            self.csrf = f"csrf-{self.calls:04d}"
            headers.append(("Set-Cookie", f"csrf={self.csrf}; Domain=app.test; Path=/"))
        variables = json.loads(str(request.params["variables"]))
        posts = self.posts[variables["user"]]
        start = int(variables.get("cursor") or 0)
        end = start + self.page_size
        timeline: dict[str, Any] = {"items": posts[start:end]}
        if end < len(posts):
            timeline["cursor"] = end
        elif not self.shapeless:
            timeline["cursor"] = None
        if self.shapeless:
            timeline.pop("cursor", None)
        return json_response({"data": {"user": {"timeline": timeline}}}, headers=headers)


class StaleOperation(FatalApiError):
    """The id of an operation is no longer the one the service uses."""


class Session(CookieAuth):
    """The session's cookies, and the operation ids the service uses today."""

    refreshable = True

    def __init__(self, cookies: str = "") -> None:
        super().__init__(cookies)
        self.operations: dict[str, str] = {}
        self.script: str | None = None
        self.starts = 0

    def ready(self, now: float) -> bool:
        return bool(self.operations) and "sid" in self

    def acquire(self, client: Client) -> Generator[Effect, Any, None]:
        if "sid" not in self or self.script is None:
            self.starts += 1
            home = yield from client._follow(Request.get(f"{SITE}/"), ensure=False)
            found = re.search(r'src="([^"]+)"', home.text)
            if not home.ok or found is None:
                raise client._failure(home, SchemaError, message="the home page has no script")
            self.script = found[1]
        script = yield from client._follow(Request.get(self.script), credentials=False)
        self.operations = {
            name: op_id
            for op_id, name in re.findall(r'queryId:"(\w+)",operationName:"(\w+)"', script.text)
        }

    def apply(self, request: Request) -> Request:
        head, _, name = request.url.rpartition("/")
        if "/graphql" in head and name in self.operations:
            request = request.replace(url=f"{head}/{self.operations[name]}/{name}")
        request = super().apply(request)
        return request.with_headers(**{"x-csrf-token": self.get("csrf") or ""})

    def invalidate(self) -> None:
        self.clear()
        self.operations = {}


class Users(Query[Item]):
    def posts(self, *, limit: int | None = None) -> Query[Item]:
        """Each user's posts.

        :param limit: Most posts for each user.
        """
        client = self._client
        assert isinstance(client, SessionToy)
        return self._each(
            lambda user: client._operation("UserPosts", limit, user=user["id"]), Query
        )


class SessionToy(Client):
    """A service read with a cookie session."""

    name = "sessiontoy"
    title = "Session Toy"
    base_url = API
    env = ("cookies",)

    def __init__(self, cookies: str = "", **options: Unpack[ClientOptions]) -> None:
        super().__init__(Session(cookies), **options)
        self.pages: list[Response] = []

    def _credential_hosts(self) -> set[str]:
        return {"app.test", "api.app.test"}

    def _error(self, response: Response) -> ApiError | None:
        if response.status == 404 and "graphql/" in response.request.url:
            return self._failure(response, StaleOperation, message="the operation id has changed")
        if response.status == 403 and response.json_or_none() is None:
            return self._failure(response, BlockedError, message="the service asked for a check")
        return super()._error(response)

    def _recover(self, error: ApiError) -> bool:
        if isinstance(error, StaleOperation):
            assert isinstance(self._auth, Session)
            self._auth.operations = {}
            return True
        return False

    def _page(self, response: Response) -> Page[Item]:
        self.pages.append(response)
        timeline = response.need("data.user.timeline")
        cursor = response.need("data.user.timeline.cursor")
        if cursor is None:
            return Page(timeline["items"])
        variables = {**json.loads(str(response.request.params["variables"])), "cursor": cursor}
        return Page(
            timeline["items"], response.request.with_params(variables=json.dumps(variables))
        )

    def _operation(self, name: str, limit: int | None, **variables: Any) -> Node[Item]:
        request = Request.get(f"graphql/{name}", variables=json.dumps(variables))
        return Limited(Paged(request, self._page), limit)

    def users(self, *ids: str) -> Users:
        """Users, by id.

        :param ids: Their ids.
        """
        return Users(self, Fixed([{"id": user_id} for user_id in ids]))
