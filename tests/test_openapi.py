"""Calls driven by OpenAPI descriptions, and GraphQL queries."""

from __future__ import annotations

import json
from typing import Any

import pytest

from socialreaper import (
    ApiError,
    ConfigurationError,
    NetworkError,
    Query,
    Request,
    ResponseError,
    SchemaError,
)
from socialreaper.graphql import GraphQL, graphql_errors
from socialreaper.openapi import OpenAPI, read_cache
from socialreaper.query import Fixed, Item, Limited, Node
from socialreaper.testing import MockTransport, instant, json_response
from socialreaper.transport import TransportError

from .toy import Toy, ToyServer

DOCUMENT: dict[str, Any] = {
    "openapi": "3.0.3",
    "info": {"title": "Toy API", "version": "1.2"},
    "servers": [{"url": "https://toy.test/api"}],
    "paths": {
        "/posts": {
            "get": {
                "operationId": "posts/list",
                "summary": "List posts",
                "tags": ["posts"],
                "parameters": [
                    {"$ref": "#/components/parameters/cursor"},
                    {"name": "max_results", "in": "query", "schema": {"type": "integer"}},
                    {
                        "name": "post.fields",
                        "in": "query",
                        "explode": False,
                        "schema": {"type": "array", "items": {"enum": ["id", "title"]}},
                    },
                    {"name": "ids", "in": "query", "schema": {"type": "array"}},
                    {"name": "X-Api-Version", "in": "header", "schema": {"type": "string"}},
                ],
            },
            "post": {"operationId": "posts/create", "summary": "Create a post"},
        },
        "/posts/{post_id}/comments": {
            "parameters": [{"name": "post_id", "in": "path", "required": True}],
            "get": {
                "operationId": "posts/list-comments",
                "summary": "List the comments on a post",
                "parameters": [
                    {"name": "sort", "in": "query", "schema": {"enum": ["new", "top"]}},
                    {"name": "session", "in": "cookie"},
                ],
            },
        },
        "/files/{path}": {
            "get": {
                "parameters": [
                    {"name": "path", "in": "path", "required": True, "x-multi-segment": True}
                ]
            }
        },
    },
    "components": {"parameters": {"cursor": {"name": "cursor", "in": "query"}}},
}


def test_reads_operations_and_parameters():
    spec = OpenAPI.from_document(DOCUMENT)
    assert (spec.title, spec.version, spec.server) == ("Toy API", "1.2", "https://toy.test/api")
    assert len(spec) == 4
    comments = spec.operation("posts/list-comments")
    assert (comments.method, comments.path) == ("GET", "/posts/{post_id}/comments")
    assert [p.name for p in comments.parameters] == ["post_id", "sort"]
    assert comments.parameter("post_id").required
    assert comments.parameter("sort").enum == ("new", "top")
    assert spec.operation("posts/list").parameter("cursor").location == "query"
    assert spec.operation("posts/list").tags == ("posts",)


def test_operations_without_an_id_are_named_by_method_and_path():
    spec = OpenAPI.from_document(DOCUMENT)
    assert spec.operation("GET /files/{path}").path == "/files/{path}"


def test_operation_names_match_loosely():
    spec = OpenAPI.from_document(DOCUMENT)
    assert spec.operation("posts_list_comments").id == "posts/list-comments"
    assert spec.operation("postsListComments").id == "posts/list-comments"
    assert "posts_list" in spec
    assert "nope" not in spec
    with pytest.raises(ConfigurationError, match=r"closest: .*posts/list"):
        spec.operation("post/lst")


def test_find_searches_and_defaults_to_reads():
    spec = OpenAPI.from_document(DOCUMENT)
    assert [op.id for op in spec.find("comments")] == ["posts/list-comments"]
    assert "posts/create" not in [op.id for op in spec.find()]
    assert "posts/create" in [op.id for op in spec.find(method=None)]


def test_building_a_request():
    spec = OpenAPI.from_document(DOCUMENT)
    request = spec.operation("posts/list").request(
        spec.server,
        max_results=10,
        post_fields=["id", "title"],
        ids=[1, 2],
        x_api_version="2",
        cursor=None,
    )
    assert request == Request(
        "GET",
        "https://toy.test/api/posts",
        {"max_results": "10", "post.fields": "id,title", "ids": ["1", "2"]},
        {"X-Api-Version": "2"},
    )


def test_path_parameters_are_quoted():
    spec = OpenAPI.from_document(DOCUMENT)
    request = spec.operation("posts/list-comments").request(post_id="a/b c")
    assert request.url == "/posts/a%2Fb%20c/comments"
    files = spec.operation("GET /files/{path}").request(path="docs/read me.md")
    assert files.url == "/files/docs/read%20me.md"
    folder = spec.operation("GET /files/{path}").request(path="docs/")
    assert folder.url == "/files/docs"


@pytest.mark.parametrize("typed", ["", ".", "..", [], ["1", ""]])
def test_a_path_parameter_that_would_change_the_path_is_refused(typed):
    spec = OpenAPI.from_document(DOCUMENT)
    with pytest.raises(ConfigurationError, match="post_id of posts/list-comments: "):
        spec.operation("posts/list-comments").request(post_id=typed)


@pytest.mark.parametrize("typed", ["", "../users", "docs/../..", "docs//read.md"])
def test_each_part_of_a_path_parameter_with_slashes_is_checked(typed):
    spec = OpenAPI.from_document(DOCUMENT)
    with pytest.raises(ConfigurationError, match=r"path of GET /files/\{path\}: "):
        spec.operation("GET /files/{path}").request(path=typed)


@pytest.mark.parametrize("explode", [None, True, False])
def test_lists_in_a_path_or_header_are_joined_with_commas(explode):
    style = {} if explode is None else {"explode": explode}
    spec = OpenAPI.from_document(
        {
            "openapi": "3.1.0",
            "paths": {
                "/things/{ids}": {
                    "get": {
                        "operationId": "things",
                        "parameters": [
                            {"name": "ids", "in": "path", "required": True, **style},
                            {"name": "X-Tags", "in": "header", **style},
                        ],
                    }
                }
            },
        }
    )
    request = spec.operation("things").request(ids=["a", "b/c,d"], x_tags=["x", "y"])
    assert request.url == "/things/a,b%2Fc%2Cd"
    assert request.headers == {"X-Tags": "x,y"}


def test_unknown_and_missing_arguments_are_reported():
    spec = OpenAPI.from_document(DOCUMENT)
    with pytest.raises(ConfigurationError, match="did you mean max_results"):
        spec.operation("posts/list").request(max_result=5)
    with pytest.raises(ConfigurationError, match="needs post_id"):
        spec.operation("posts/list-comments").request(sort="new")


def test_swagger_2_documents():
    spec = OpenAPI.from_document(
        {
            "swagger": "2.0",
            "host": "api.old.test",
            "basePath": "/v1",
            "schemes": ["https"],
            "paths": {
                "/things": {
                    "get": {
                        "parameters": [
                            {"name": "ids", "in": "query", "type": "array"},
                            {"name": "tag", "in": "query", "collectionFormat": "multi"},
                        ]
                    }
                }
            },
        }
    )
    operation = spec.operation("GET /things")
    request = operation.request(spec.server, ids=[1, 2], tag=["a", "b"])
    assert request.url == "https://api.old.test/v1/things"
    assert request.params == {"ids": "1,2", "tag": ["a", "b"]}


def test_the_compact_index_round_trips():
    spec = OpenAPI.from_document(DOCUMENT)
    index = json.loads(json.dumps(spec.to_index()))
    again = OpenAPI.from_document(index)
    assert again.server == spec.server
    assert list(again) == list(spec)
    assert len(json.dumps(index)) < len(json.dumps(DOCUMENT))


def test_load_from_a_file_and_yaml(tmp_path):
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(DOCUMENT))
    assert len(OpenAPI.load(path)) == 4
    yaml_text = "openapi: 3.0.0\npaths:\n  /a:\n    get:\n      operationId: getA\n"
    assert OpenAPI.parse(yaml_text).operation("getA").path == "/a"
    with pytest.raises(ConfigurationError):
        OpenAPI.parse("[1, 2]")


def test_descriptions_that_cannot_be_read_are_configuration_errors(tmp_path):
    with pytest.raises(ConfigurationError, match=r"cannot read .*missing\.json"):
        Toy(spec=tmp_path / "missing.json").operations()
    broken = tmp_path / "broken.yaml"
    broken.write_text("openapi: 3.0.0\npaths: [/a, /b\n")
    with pytest.raises(ConfigurationError, match="neither JSON nor valid YAML: while parsing"):
        Toy(spec=broken).operations()
    with pytest.raises(ConfigurationError, match="not an OpenAPI description"):
        OpenAPI.parse('{"title": "Sign in"}')
    with pytest.raises(ConfigurationError, match="paths of the OpenAPI description"):
        OpenAPI.from_document({"openapi": "3.0.0", "paths": ["/a"]})


def test_misshapen_lists_in_a_description_are_left_out():
    spec = OpenAPI.from_document(
        {
            "openapi": "3.0.0",
            "info": "Toy",
            "paths": {
                "/a": {"parameters": None, "get": {"operationId": "a", "parameters": None}},
                "/b": {"get": {"operationId": "b", "parameters": {"q": 1}, "tags": "posts"}},
            },
        }
    )
    assert [(op.id, op.parameters, op.tags) for op in spec] == [("a", (), ()), ("b", (), ())]
    assert spec.title == ""


# -- through a client --------------------------------------------------------


class Described(Toy):
    openapi_url = "https://specs.test/toy.json"


def described(**options: Any) -> tuple[Described, ToyServer, list[Request]]:
    server = ToyServer(posts=5, comments=3, page_size=2)
    downloads: list[Request] = []

    def handle(request: Request):
        if request.url == Described.openapi_url:
            downloads.append(request)
            return json_response(DOCUMENT)
        return server(request)

    client = Described(transport=MockTransport(handle), **options)
    instant(client)
    return client, server, downloads


def test_call_pages_through_an_operation(collect):
    client, server, downloads = described()
    comments = collect(client.call("posts/list-comments", post_id="p1"))
    assert [c["id"] for c in comments] == ["p1c0", "p1c1", "p1c2"]
    assert server.paths == ["/posts/p1/comments"] * 2
    assert len(downloads) == 1


def test_the_description_is_downloaded_without_credentials_and_cached():
    client, _, downloads = described()
    client.call("posts/list", limit=1).collect()
    assert "Authorization" not in downloads[0].headers
    assert read_cache(Described.openapi_url) is not None
    # A second client finds it in the cache directory.
    other, _, more = described()
    other.call("posts/list", limit=1).collect()
    assert more == []
    other.operations(refresh=True)
    assert len(more) == 1


def test_call_with_a_limit_and_resume():
    client, _, _ = described()
    query = client.call("posts_list", limit=4)
    iterator = iter(query)
    first = [next(iterator)["id"], next(iterator)["id"], next(iterator)["id"]]
    rest = [post["id"] for post in query.resume(iterator.checkpoint)]
    assert first + rest == ["p0", "p1", "p2", "p3"]


def test_call_stopped_by_its_limit_continues_when_the_limit_is_raised(tmp_path):
    client, server, _ = described()
    transport = client._transport
    progress = tmp_path / "posts.json"

    def run(limit: int) -> list[str]:
        return [post["id"] for post in client.call("posts/list", limit=limit).resumable(progress)]

    assert run(2) == ["p0", "p1"]
    server.paths.clear()
    assert run(4) == ["p2", "p3"]
    assert server.paths == ["/posts"]
    sent = len(transport.requests)
    assert run(4) == []
    assert len(transport.requests) == sent


def test_call_takes_params_that_clash_with_its_own_keywords():
    client, _, _ = described()
    client._spec_source = {
        **DOCUMENT,
        "paths": {
            "/posts": {
                "get": {
                    "operationId": "posts/list",
                    "parameters": [{"name": "limit", "in": "query"}],
                }
            }
        },
    }
    assert len(client.call("posts/list", params={"limit": 7}, limit=1).collect()) == 1
    assert client._transport.requests[-1].params == {"limit": "7"}


def test_call_uses_an_overridden_base_url():
    client, _, _ = described(base_url="https://sandbox.toy.test/api", spec=DOCUMENT)
    transport = client._transport
    transport._handler = lambda request: json_response({"items": []})
    client.call("posts/list").collect()
    assert transport.requests[-1].url == "https://sandbox.toy.test/api/posts"


def test_paginate_and_call_follow_a_list_with_the_node_from_paged():
    class Listed(Described):
        def _paged(self, request: Request, limit: int | None) -> Node[Item]:
            return Fixed([{"url": request.url, "limit": limit}])

    client = Listed(transport=MockTransport([]), spec=DOCUMENT)
    assert client.paginate("posts", limit=3).collect() == [{"url": "posts", "limit": 3}]
    assert client.call("posts/list", limit=2).collect() == [
        {"url": "https://toy.test/api/posts", "limit": 2}
    ]


def test_call_refuses_operations_that_write():
    client, server, _ = described()
    with pytest.raises(ConfigurationError, match="only reads"):
        client.call("posts/create").collect()
    assert server.paths == []


def test_call_reports_bad_arguments_before_any_api_request():
    client, server, _ = described()
    with pytest.raises(ConfigurationError, match="no parameter 'srt'"):
        client.call("posts/list-comments", post_id="p0", srt="new").collect()
    assert server.paths == []


def test_operations_lists_and_searches(mode):
    import asyncio

    client, _, _ = described()
    if mode == "sync":
        found = client.operations("comments")
    else:
        found = asyncio.run(client.aoperations("comments"))
    assert [op.id for op in found] == ["posts/list-comments"]


def test_a_given_spec_is_used_instead_of_downloading(tmp_path):
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(DOCUMENT))
    client, _, downloads = described(spec=path)
    assert len(client.operations()) == 3
    assert downloads == []


def test_a_platform_without_a_description_says_so():
    client = Toy(transport=MockTransport([]))
    with pytest.raises(ConfigurationError, match="does not publish an OpenAPI description"):
        client.call("anything").collect()


def test_download_failures_are_api_errors():
    client = Described(transport=MockTransport([json_response({}, 404)]))
    with pytest.raises(ApiError, match="could not download"):
        client.operations()
    client = Described(transport=MockTransport([TransportError("offline")]))
    with pytest.raises(NetworkError):
        client.operations()


@pytest.mark.parametrize(
    "page",
    [
        "<html>\n<head><style>body { color: red; }</style></head>\n</html>\n",
        '<html><body style="color: red">Sign in</body></html>',
    ],
    ids=["not YAML", "YAML"],
)
def test_a_page_downloaded_in_place_of_the_description_is_a_response_error(page):
    client = Described(transport=MockTransport([json_response(text=page)]))
    with pytest.raises(ResponseError, match="could not read the OpenAPI description") as caught:
        client.operations()
    assert caught.value.status == 200
    assert caught.value.request.url == Described.openapi_url
    assert read_cache(Described.openapi_url) is None


# -- GraphQL -----------------------------------------------------------------

QUERY = "query($cursor: String) { repo { issues(first: 2, after: $cursor) { nodes { n } pageInfo { hasNextPage endCursor } } } }"


def graphql_client(pages: list[dict[str, Any]]) -> tuple[Toy, MockTransport]:
    transport = MockTransport([json_response(page) for page in pages])
    client = Toy(transport=transport)
    instant(client)
    return client, transport


def connection(numbers: list[int], cursor: str | None) -> dict[str, Any]:
    return {
        "data": {
            "repo": {
                "issues": {
                    "nodes": [{"n": n} for n in numbers],
                    "pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor},
                }
            }
        }
    }


def test_graphql_follows_a_connection(collect):
    pages = [connection([1, 2], "c1"), connection([3, 4], "c2"), connection([5], None)]
    client, transport = graphql_client(pages + pages)
    node = GraphQL("https://toy.test/graphql", QUERY, {"owner": "x"}, path="repo.issues")
    assert collect(Query(client, node)) == [{"n": n} for n in range(1, 6)]
    bodies = [request.json for request in transport.requests[:3]]
    assert [body["variables"] for body in bodies] == [
        {"owner": "x", "cursor": None},
        {"owner": "x", "cursor": "c1"},
        {"owner": "x", "cursor": "c2"},
    ]
    assert transport.requests[0].method == "POST"
    assert transport.requests[0].headers["Authorization"] == "Bearer good-token"


def test_graphql_starts_after_a_cursor_in_the_variables():
    client, transport = graphql_client([connection([3, 4], "c2"), connection([5], None)])
    node = GraphQL("https://toy.test/graphql", QUERY, {"cursor": "c1"}, path="repo.issues")
    assert Query(client, node).collect() == [{"n": n} for n in range(3, 6)]
    assert [request.json["variables"] for request in transport.requests] == [
        {"cursor": "c1"},
        {"cursor": "c2"},
    ]


def test_graphql_limit_and_edges():
    edges = {
        "data": {
            "search": {
                "edges": [{"node": {"n": 1}}, {"node": {"n": 2}}, {"node": None}],
                "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
            }
        }
    }
    client, transport = graphql_client([edges])
    node = GraphQL("https://toy.test/graphql", "q", path="search", limit=2)
    assert Query(client, node).collect() == [{"n": 1}, {"n": 2}]
    assert len(transport.requests) == 1


def test_graphql_without_a_path_yields_data_once():
    client, transport = graphql_client([{"data": {"viewer": {"login": "me"}}}])
    node = GraphQL("https://toy.test/graphql", "{ viewer { login } }")
    assert Query(client, node).collect() == [{"viewer": {"login": "me"}}]
    assert transport.requests[0].json == {"query": "{ viewer { login } }", "variables": {}}


def test_graphql_resumes_from_a_checkpoint():
    pages = [connection([1, 2], "c1"), connection([3, 4], None)]
    client, _ = graphql_client([pages[0], pages[1], pages[1]])
    query = Query(client, GraphQL("https://toy.test/graphql", QUERY, path="repo.issues"))
    iterator = iter(query)
    taken = [next(iterator), next(iterator), next(iterator)]
    rest = query.resume(json.loads(json.dumps(iterator.checkpoint))).collect()
    assert taken + rest == [{"n": n} for n in range(1, 5)]


@pytest.mark.parametrize("cursor", ["cursor", "token", "key"])
@pytest.mark.parametrize("start", [None, "c0"])
def test_graphql_continues_whatever_its_cursor_is_called(tmp_path, collect, cursor, start):
    pages = [connection([1, 2], "c1"), connection([3, 4], "c2"), connection([5], None)]

    def query(secret: str, *answers: dict[str, Any]) -> tuple[Query[Any], MockTransport]:
        client, transport = graphql_client(list(answers))
        variables = {"secret": secret, cursor: start}
        text = QUERY.replace("$cursor", f"${cursor}")
        node = GraphQL(
            "https://toy.test/graphql", text, variables, "repo.issues", cursor_variable=cursor
        )
        return Query(client, node), transport

    progress = tmp_path / "issues.checkpoint"
    iterator = iter(query("OLD", *pages)[0].resumable(progress, every=0))
    taken = [next(iterator) for _ in range(3)]
    iterator.save_checkpoint()
    saved = json.loads(progress.read_text())["checkpoint"]
    assert "OLD" not in progress.read_text()
    same, renewed = query("OLD", *pages[1:]), query("NEW", *pages[1:])
    for (again, transport), secret in [
        ((same[0].resumable(progress), same[1]), "OLD"),
        ((renewed[0].resume(saved), renewed[1]), "NEW"),
    ]:
        assert taken + collect(again) == [{"n": n} for n in range(1, 6)]
        assert [request.json["variables"] for request in transport.requests] == [
            {"secret": secret, cursor: "c1"},
            {"secret": secret, cursor: "c2"},
        ]


def test_graphql_errors_without_data_raise():
    body = {"errors": [{"type": "NOT_FOUND", "message": "Could not resolve to a Repository"}]}
    client, _ = graphql_client([body])
    assert graphql_errors(json_response(body))[0]["type"] == "NOT_FOUND"
    assert graphql_errors(json_response([1])) == []
    with pytest.raises(ResponseError, match="Could not resolve"):
        Query(client, GraphQL("https://toy.test/graphql", "q", path="repo.issues")).collect()


def test_graphql_a_missing_object_is_empty_and_bad_queries_are_explained():
    client, _ = graphql_client([{"data": {"repo": None}}])
    assert (
        Query(client, GraphQL("https://toy.test/graphql", "q", path="repo.issues")).collect() == []
    )

    client, _ = graphql_client([{"data": {"repo": {"issues": {"totalCount": 3}}}}])
    with pytest.raises(ConfigurationError, match="nodes"):
        Query(client, GraphQL("https://toy.test/graphql", "q", path="repo.issues")).collect()

    client, _ = graphql_client([{"data": {"repo": {"issues": {"nodes": [{"n": 1}]}}}}])
    with pytest.raises(ConfigurationError, match="pageInfo"):
        Query(client, GraphQL("https://toy.test/graphql", "q", path="repo.issues")).collect()


@pytest.mark.parametrize(
    "info", [{"hasNextPage": True}, {"endCursor": "c1"}], ids=["no endCursor", "no hasNextPage"]
)
def test_graphql_page_info_needs_both_fields(info):
    page = {"data": {"repo": {"issues": {"nodes": [{"n": 1}, {"n": 2}], "pageInfo": info}}}}
    client, _ = graphql_client([page])
    iterator = iter(Query(client, GraphQL("https://toy.test/graphql", QUERY, path="repo.issues")))
    assert [next(iterator), next(iterator)] == [{"n": 1}, {"n": 2}]
    with pytest.raises(ConfigurationError, match="must select pageInfo"):
        next(iterator)


@pytest.mark.parametrize("cursor", [None, ""])
def test_graphql_another_page_without_a_cursor_is_a_schema_error(cursor):
    page = connection([1, 2], "c1")
    page["data"]["repo"]["issues"]["pageInfo"]["endCursor"] = cursor
    client, _ = graphql_client([page])
    iterator = iter(Query(client, GraphQL("https://toy.test/graphql", QUERY, path="repo.issues")))
    assert [next(iterator), next(iterator)] == [{"n": 1}, {"n": 2}]
    with pytest.raises(SchemaError, match="has another page but no endCursor") as caught:
        next(iterator)
    assert caught.value.response is not None
    assert caught.value.checkpoint == iterator.checkpoint


@pytest.mark.parametrize(
    ("info", "error"),
    [
        ({"hasNextPage": True}, ConfigurationError),
        ({"hasNextPage": True, "endCursor": None}, SchemaError),
    ],
)
@pytest.mark.parametrize("total", [False, True], ids=["limit", "total"])
def test_graphql_a_limit_reached_in_time_needs_no_next_page(collect, info, error, total):
    pages = {None: connection([1, 2], "c1"), "c1": connection([3, 4], "c2")}
    pages["c1"]["data"]["repo"]["issues"]["pageInfo"] = info
    client = Toy(
        transport=MockTransport(
            lambda request: json_response(pages[request.json["variables"]["cursor"]])
        )
    )

    def query(limit: int) -> Query[Any]:
        node = GraphQL(
            "https://toy.test/graphql", QUERY, path="repo.issues", limit=None if total else limit
        )
        return Query(client, node).limit(limit) if total else Query(client, node)

    assert collect(query(4)) == [{"n": n} for n in range(1, 5)]
    iterator = iter(query(4))
    assert len(list(iterator)) == 4
    # The list has not ended there, so a higher limit does not pass for the end of it.
    with pytest.raises(error):
        collect(query(5).resume(iterator.checkpoint))


@pytest.mark.parametrize(
    ("text", "variable"),
    [
        ("query { repo { issues(first: 2) { ... } } }", "cursor"),
        ("query($cursorId: ID) { repo(id: $cursorId) { issues(first: 2) { ... } } }", "cursor"),
        (QUERY, "after"),
    ],
    ids=["no variable", "a longer name", "another name"],
)
def test_graphql_a_query_that_does_not_use_the_cursor_gives_one_page(collect, text, variable):
    client = Toy(transport=MockTransport(lambda _: json_response(connection([1, 2], "c1"))))

    def query(limit: int | None = None) -> Query[Any]:
        node = GraphQL(
            "https://toy.test/graphql", text, path="repo.issues", cursor_variable=variable
        )
        return Query(client, Limited(node, limit))

    iterator = iter(query())
    assert [next(iterator), next(iterator)] == [{"n": 1}, {"n": 2}]
    with pytest.raises(ConfigurationError, match=rf"must declare \${variable}: String"):
        next(iterator)
    with pytest.raises(ConfigurationError, match="must declare"):
        collect(query().resume(iterator.checkpoint))
    assert collect(query(2)) == [{"n": 1}, {"n": 2}]


def test_graphql_a_list_that_ends_on_its_first_page_needs_no_cursor():
    client, _ = graphql_client([connection([1, 2], None)])
    node = GraphQL("https://toy.test/graphql", "query { ... }", path="repo.issues")
    assert Query(client, node).collect() == [{"n": 1}, {"n": 2}]


@pytest.mark.parametrize("limit", [None, 3])
def test_graphql_a_cursor_that_the_connection_ignores_repeats_nothing(collect, limit):
    # Declared and never passed on, so every page is the first one.
    text = QUERY.replace(", after: $cursor", "")
    client = Toy(transport=MockTransport(lambda _: json_response(connection([1, 2], "c1"))))
    query = Query(
        client, GraphQL("https://toy.test/graphql", text, path="repo.issues", limit=limit)
    )
    iterator = iter(query)
    assert [next(iterator), next(iterator)] == [{"n": 1}, {"n": 2}]
    for _ in range(2):
        with pytest.raises(SchemaError, match="answered a cursor with the same cursor"):
            next(iterator)
    with pytest.raises(SchemaError):
        collect(query.resume(iterator.checkpoint))


def test_graphql_can_yield_edges():
    page = {
        "data": {
            "repo": {
                "stars": {
                    "edges": [{"starredAt": "2026-01-01", "node": {"login": "a"}}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        }
    }
    client, _ = graphql_client([page])
    node = GraphQL("https://toy.test/graphql", "q", path="repo.stars", edges=True)
    assert Query(client, node).collect() == [{"starredAt": "2026-01-01", "node": {"login": "a"}}]


def test_fetch_and_paginate_send_headers():
    transport = MockTransport(lambda request: json_response({"items": [{"id": 1}]}))
    client = Toy(transport=transport)
    client.fetch("posts", headers={"Accept": "application/vnd.toy+json"})
    client.paginate("posts", headers={"Accept": "text/x-toy"}).collect()
    assert [r.headers["Accept"] for r in transport.requests] == [
        "application/vnd.toy+json",
        "text/x-toy",
    ]
