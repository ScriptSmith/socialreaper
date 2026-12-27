"""Queries against GraphQL APIs.

GraphQL lets the caller say exactly which fields to fetch, so there is
nothing for socialreaper to wrap method by method: write the query, and
:class:`GraphQL` sends it and follows one connection's cursor to the end::

    query = '''
      query($owner: String!, $name: String!, $cursor: String) {
        repository(owner: $owner, name: $name) {
          discussions(first: 50, after: $cursor) {
            nodes { title url }
            pageInfo { hasNextPage endCursor }
          }
        }
      }
    '''
    github.graphql(query, {"owner": "python", "name": "cpython"},
                   path="repository.discussions")

Pagination follows the Relay convention that most GraphQL APIs use: the
connection at ``path`` has ``nodes`` (or ``edges`` with ``node``) and a
``pageInfo`` with ``hasNextPage`` and ``endCursor``, and the query takes the
cursor in a variable.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .exceptions import ConfigurationError, ResponseError, SchemaError
from .http import Request, Response
from .query import Flow, Item, Limited, Node, Page, Paged, State

if TYPE_CHECKING:
    from .client import Client

__all__ = ["GraphQL", "graphql_errors"]


def graphql_errors(response: Response) -> list[dict[str, Any]]:
    """The ``errors`` of a GraphQL response; empty if it has none or is not GraphQL."""
    body = response.json_or_none()
    errors = body.get("errors") if isinstance(body, dict) else None
    if not isinstance(errors, list):
        return []
    return [error for error in errors if isinstance(error, dict)]


@dataclass(frozen=True)
class GraphQL(Node[Item]):
    """Sends a GraphQL query and yields the nodes of one connection.

    :param url: The GraphQL endpoint.
    :param query: The query document.
    :param variables: Its variables.
    :param path: Dotted path from ``data`` to the connection to page through,
        such as ``"repository.issues"``. Without it the query is sent once
        and the whole ``data`` object is the only item.
    :param limit: Stop after this many nodes.
    :param cursor_variable: Name of the query variable that takes the cursor.
        A value for it in ``variables`` starts the connection after that cursor.
    :param edges: Yield the connection's edges instead of their nodes, for
        fields that live on the edge (such as when a star was given).
    """

    url: str
    query: str
    variables: Mapping[str, Any] = field(default_factory=dict)
    path: str | None = None
    limit: int | None = None
    cursor_variable: str = "cursor"
    edges: bool = False

    def _request(self, cursor: str | None) -> Request:
        variables = dict(self.variables)
        if self.path is not None:
            variables[self.cursor_variable] = cursor
        return Request("POST", self.url, json={"query": self.query, "variables": variables})

    def _parse(self, client: Client, response: Response) -> Page[Item]:
        body = response.json()
        errors = graphql_errors(response)
        data = body.get("data") if isinstance(body, dict) else None
        if errors and data is None:
            message = "; ".join(str(error.get("message", "")) for error in errors)
            raise client._failure(response, ResponseError, message=message or "GraphQL error")
        if not isinstance(data, dict):
            raise client._failure(response, ResponseError, message="GraphQL response has no data")
        if self.path is None:
            return Page([data])
        connection: Any = data
        for part in self.path.split("."):
            connection = connection.get(part) if isinstance(connection, dict) else None
            if connection is None and errors:
                # The errors say why it is missing, and the rest of the list is
                # still there: ending here would pass for the end of it.
                message = "; ".join(str(error.get("message", "")) for error in errors)
                raise client._failure(response, ResponseError, message=message or "GraphQL error")
            if connection is None:
                # A null on the way means the object does not exist or is hidden.
                return Page([])
        if not isinstance(connection, dict):
            raise ConfigurationError(f"{self.path!r} is not a connection in the response")
        if self.edges:
            if not isinstance(connection.get("edges"), list):
                raise ConfigurationError(
                    f"the connection at {self.path!r} needs 'edges' in the query"
                )
            nodes = [edge for edge in connection["edges"] if edge]
        elif isinstance(connection.get("nodes"), list):
            nodes = [node for node in connection["nodes"] if node is not None]
        elif isinstance(connection.get("edges"), list):
            nodes = [edge["node"] for edge in connection["edges"] if edge and edge.get("node")]
        else:
            raise ConfigurationError(
                f"the connection at {self.path!r} needs 'nodes' or 'edges {{ node }}' in the query"
            )
        info = connection.get("pageInfo")
        if not (isinstance(info, dict) and "hasNextPage" in info and "endCursor" in info):
            problem: Exception = ConfigurationError(
                f"to page through {self.path!r} the query must select "
                "pageInfo { hasNextPage endCursor }"
            )
            return Page(nodes, problem=problem)
        if not info["hasNextPage"]:
            return Page(nodes)
        name = self.cursor_variable
        if not re.search(rf"\$\s*{re.escape(name)}(?!\w)", self.query):
            problem = ConfigurationError(
                f"to page through {self.path!r} the query must declare ${name}: String and "
                f"pass it to the connection, as after: ${name}"
            )
            return Page(nodes, problem=problem)
        if not info["endCursor"]:
            problem = client._failure(
                response,
                SchemaError,
                message=f"the connection at {self.path!r} has another page but no endCursor",
            )
            return Page(nodes, problem=problem)
        following = self._request(str(info["endCursor"]))
        if following == response.request:
            problem = client._failure(
                response,
                SchemaError,
                message=(
                    f"the connection at {self.path!r} answered a cursor with the same cursor, "
                    f"which leads to no next page. Check that the query passes ${name} to it, "
                    f"as after: ${name}"
                ),
            )
            # A page ends at its cursor, so these nodes come from before the one it was given.
            return Page([], problem=problem)
        return Page(nodes, following)

    def flow(self, client: Client, state: State | None) -> Flow[Item]:
        paged = Paged(
            self._request(self.variables.get(self.cursor_variable)),
            lambda response: self._parse(client, response),
        )
        return Limited(paged, self.limit).flow(client, state)
