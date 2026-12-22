"""Calling API operations straight from a platform's OpenAPI description.

The friendly methods on each client cover what most people need. For the
rest, a platform's own OpenAPI document already lists every operation and its
parameters, so there is no need for socialreaper to mirror them as hundreds
of methods::

    github.call("issues/list-for-repo", owner="python", repo="cpython", state="all")

:class:`OpenAPI` reads a description (OpenAPI 3.x or Swagger 2.0) into a small
index of :class:`Operation` objects, each of which can turn keyword arguments
into a :class:`~socialreaper.http.Request`. Argument names are matched
loosely, so ``max_results``, ``maxResults`` and ``tweet_fields`` find
``max_results``, ``maxResults`` and ``tweet.fields``.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import sys
import time
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .exceptions import ConfigurationError
from .http import CREDENTIAL_HEADERS, CREDENTIAL_PARAMS, Hidden, Request, credential_header
from .util import segment, segments

__all__ = ["OpenAPI", "Operation", "Parameter", "cache_dir"]

_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")
#: How long a downloaded description is reused before it is fetched again.
CACHE_SECONDS = 7 * 24 * 3600


def _loose(name: str) -> str:
    """A name with case and punctuation removed, for forgiving matches."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def credential_argument(name: str) -> bool:
    """Whether the value of the argument called ``name`` is a credential.

    Names are matched as forgivingly as an operation matches them, so
    ``accessToken`` and ``x_api_key`` are credentials too. How a name ends says
    so only for one that starts like a header's: GitHub's ``hide_secret`` is an
    ordinary parameter.
    """
    words = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|[^A-Za-z0-9]+", "-", name).lower()
    if words.replace("-", "_") in CREDENTIAL_PARAMS or words in CREDENTIAL_HEADERS:
        return True
    return words.startswith("x-") and credential_header(words)


def redact_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """The arguments of a call with the values of credentials hidden, going by their names."""
    return {
        name: Hidden(value) if credential_argument(name) else value
        for name, value in arguments.items()
    }


@dataclass(frozen=True, slots=True)
class Parameter:
    """One parameter of an operation."""

    name: str
    location: str = "query"
    required: bool = False
    description: str = ""
    enum: tuple[str, ...] = ()
    #: Whether a list value in the query repeats the parameter (true) or is joined
    #: with commas. A list in a path or header is always joined with commas.
    explode: bool = True
    #: Whether a path value may contain ``/``.
    multi_segment: bool = False

    def to_index(self) -> dict[str, Any]:
        data: dict[str, Any] = {"name": self.name}
        if self.location != "query":
            data["in"] = self.location
        if self.required:
            data["required"] = True
        if self.description:
            data["description"] = self.description
        if self.enum:
            data["enum"] = list(self.enum)
        if not self.explode:
            data["explode"] = False
        if self.multi_segment:
            data["multi_segment"] = True
        return data

    @classmethod
    def from_index(cls, data: Mapping[str, Any]) -> Parameter:
        return cls(
            name=data["name"],
            location=data.get("in", "query"),
            required=bool(data.get("required", False)),
            description=data.get("description", ""),
            enum=tuple(data.get("enum", ())),
            explode=bool(data.get("explode", True)),
            multi_segment=bool(data.get("multi_segment", False)),
        )


@dataclass(frozen=True, slots=True)
class Operation:
    """One operation of an API: a method, a path and the parameters it takes."""

    id: str
    method: str
    path: str
    summary: str = ""
    parameters: tuple[Parameter, ...] = ()
    deprecated: bool = False
    tags: tuple[str, ...] = field(default=())

    def parameter(self, name: str) -> Parameter | None:
        """Find a parameter by name, forgiving case and punctuation."""
        for parameter in self.parameters:
            if parameter.name == name:
                return parameter
        wanted = _loose(name)
        matches = [p for p in self.parameters if _loose(p.name) == wanted]
        return matches[0] if len(matches) == 1 else None

    def request(self, server: str = "", /, **arguments: Any) -> Request:
        """Build the request for this operation from keyword arguments.

        ``None`` values are left out. List values in the query repeat the
        parameter or are joined with commas, as the description says. In a
        path or header they are joined with commas.

        :raises ConfigurationError: For an argument the operation does not
            have, a required parameter that is missing, or an empty string,
            ``.`` or ``..`` where a part of the path goes.
        """
        path = self.path
        params: dict[str, Any] = {}
        headers: dict[str, str] = {}
        given: set[str] = set()
        for name, value in arguments.items():
            parameter = self.parameter(name)
            if parameter is None:
                known = [p.name for p in self.parameters]
                close = difflib.get_close_matches(name, known, n=3, cutoff=0.5)
                hint = f"; did you mean {', '.join(close)}?" if close else ""
                raise ConfigurationError(
                    f"{self.id} has no parameter {name!r}{hint} "
                    f"(it takes: {', '.join(known) or 'nothing'})"
                )
            if value is None:
                continue
            given.add(parameter.name)
            many = isinstance(value, (list, tuple, set, frozenset))
            items = value if many else (value,)
            if parameter.location == "path":
                quoted = segments if parameter.multi_segment else segment
                try:
                    text = ",".join(quoted(item) for item in items or ("",))
                except ConfigurationError as exc:
                    raise ConfigurationError(f"{parameter.name} of {self.id}: {exc}") from None
                path = path.replace("{" + parameter.name + "}", text)
            elif parameter.location == "header":
                headers[parameter.name] = ",".join(str(item) for item in items)
            elif many and not parameter.explode:
                params[parameter.name] = ",".join(str(item) for item in items)
            else:
                params[parameter.name] = value
        missing = [p.name for p in self.parameters if p.required and p.name not in given]
        if missing:
            raise ConfigurationError(f"{self.id} needs {', '.join(missing)}")
        return Request(
            self.method, f"{server.rstrip('/')}{path}" if server else path, params, headers
        )

    def to_index(self) -> dict[str, Any]:
        data: dict[str, Any] = {"method": self.method, "path": self.path}
        if self.summary:
            data["summary"] = self.summary
        if self.parameters:
            data["parameters"] = [parameter.to_index() for parameter in self.parameters]
        if self.deprecated:
            data["deprecated"] = True
        if self.tags:
            data["tags"] = list(self.tags)
        return data


def _resolve(document: Mapping[str, Any], node: Any) -> Any:
    """Follow a local ``$ref``."""
    seen = 0
    while isinstance(node, Mapping) and "$ref" in node and seen < 10:
        target: Any = document
        reference = str(node["$ref"])
        if not reference.startswith("#/"):
            return {}
        for part in reference[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            target = target.get(part, {}) if isinstance(target, Mapping) else {}
        node = target
        seen += 1
    return node


def _list(value: Any) -> list[Any]:
    """``value`` if it is a list, and an empty list otherwise."""
    return value if isinstance(value, list) else []


def _parameter(document: Mapping[str, Any], raw: Any) -> Parameter | None:
    raw = _resolve(document, raw)
    if not isinstance(raw, Mapping) or "name" not in raw:
        return None
    location = str(raw.get("in", "query"))
    if location not in ("path", "query", "header"):
        return None
    schema = _resolve(document, raw.get("schema", raw))
    items = _resolve(document, schema.get("items", {})) if isinstance(schema, Mapping) else {}
    enum = schema.get("enum") if isinstance(schema, Mapping) else None
    if not enum and isinstance(items, Mapping):
        enum = items.get("enum")
    if "explode" in raw:
        explode = bool(raw["explode"])
    elif "collectionFormat" in raw:  # Swagger 2.0
        explode = raw["collectionFormat"] == "multi"
    elif "style" in raw:
        explode = raw["style"] == "form"
    else:
        # OpenAPI 3 repeats by default; Swagger 2.0 joined with commas by default.
        explode = "swagger" not in document
    return Parameter(
        name=str(raw["name"]),
        location=location,
        required=bool(raw.get("required", location == "path")),
        description=" ".join(str(raw.get("description", "")).split())[:300],
        enum=tuple(str(value) for value in enum or ()),
        explode=explode,
        multi_segment=bool(raw.get("x-multi-segment", False)),
    )


def _server(document: Mapping[str, Any]) -> str:
    servers = document.get("servers")
    if isinstance(servers, list) and servers and isinstance(servers[0], Mapping):
        url = str(servers[0].get("url", ""))
        variables = servers[0].get("variables") or {}
        for name, variable in variables.items():
            url = url.replace("{" + name + "}", str(variable.get("default", "")))
        return url.rstrip("/") if url.startswith("http") else ""
    host = document.get("host")
    if host:
        schemes = document.get("schemes") or ["https"]
        scheme = "https" if "https" in schemes else schemes[0]
        return f"{scheme}://{host}{document.get('basePath', '')}".rstrip("/")
    return ""


class OpenAPI:
    """The operations of an API, read from its OpenAPI description."""

    def __init__(
        self,
        operations: Iterable[Operation],
        *,
        server: str = "",
        title: str = "",
        version: str = "",
    ) -> None:
        self.server = server
        self.title = title
        self.version = version
        self._operations: dict[str, Operation] = {op.id: op for op in operations}
        self._loose: dict[str, str] = {}
        for name in self._operations:
            self._loose.setdefault(_loose(name), name)

    def __len__(self) -> int:
        return len(self._operations)

    def __iter__(self) -> Iterator[Operation]:
        return iter(self._operations.values())

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and (name in self._operations or _loose(name) in self._loose)

    @classmethod
    def from_document(cls, document: Mapping[str, Any]) -> OpenAPI:
        """Read an OpenAPI 3.x or Swagger 2.0 document, or an index from :meth:`to_index`."""
        if "socialreaper_index" in document:
            return cls._from_index(document)
        if not {"openapi", "swagger", "paths"} & document.keys():
            raise ConfigurationError(
                "this is not an OpenAPI description: it has no openapi, swagger or paths field"
            )
        operations: list[Operation] = []
        paths = document.get("paths") or {}
        if not isinstance(paths, Mapping):
            raise ConfigurationError("the paths of the OpenAPI description are not an object")
        for path, item in paths.items():
            item = _resolve(document, item)
            if not isinstance(item, Mapping):
                continue
            shared = [_parameter(document, raw) for raw in _list(item.get("parameters"))]
            for method in _METHODS:
                raw = item.get(method)
                if not isinstance(raw, Mapping):
                    continue
                own = [_parameter(document, entry) for entry in _list(raw.get("parameters"))]
                merged: dict[tuple[str, str], Parameter] = {}
                for parameter in [*shared, *own]:
                    if parameter is not None:
                        merged[(parameter.location, parameter.name)] = parameter
                operations.append(
                    Operation(
                        id=str(raw.get("operationId") or f"{method.upper()} {path}"),
                        method=method.upper(),
                        path=str(path),
                        summary=" ".join(
                            str(raw.get("summary") or raw.get("description") or "").split()
                        )[:200],
                        parameters=tuple(merged.values()),
                        deprecated=bool(raw.get("deprecated", False)),
                        tags=tuple(str(tag) for tag in _list(raw.get("tags"))),
                    )
                )
        info = document.get("info")
        if not isinstance(info, Mapping):
            info = {}
        return cls(
            operations,
            server=_server(document),
            title=str(info.get("title", "")),
            version=str(info.get("version", "")),
        )

    @classmethod
    def _from_index(cls, document: Mapping[str, Any]) -> OpenAPI:
        operations = [
            Operation(
                id=name,
                method=entry["method"],
                path=entry["path"],
                summary=entry.get("summary", ""),
                parameters=tuple(Parameter.from_index(p) for p in entry.get("parameters", ())),
                deprecated=bool(entry.get("deprecated", False)),
                tags=tuple(entry.get("tags", ())),
            )
            for name, entry in document.get("operations", {}).items()
        ]
        return cls(
            operations,
            server=document.get("server", ""),
            title=document.get("title", ""),
            version=document.get("version", ""),
        )

    @classmethod
    def parse(cls, text: str | bytes) -> OpenAPI:
        """Read a description from JSON text, or from YAML if PyYAML is installed."""
        try:
            document = json.loads(text)
        except ValueError:
            try:
                import yaml
            except ImportError as exc:
                raise ConfigurationError(
                    "this OpenAPI description is not JSON; reading YAML needs PyYAML "
                    "(pip install 'socialreaper[yaml]')"
                ) from exc
            try:
                document = yaml.safe_load(text)
            except yaml.YAMLError as exc:
                problem = " ".join(str(exc).split())
                raise ConfigurationError(
                    f"the OpenAPI description is neither JSON nor valid YAML: {problem}"
                ) from exc
        if not isinstance(document, Mapping):
            raise ConfigurationError("the OpenAPI description is not an object")
        return cls.from_document(document)

    @classmethod
    def load(cls, source: str | os.PathLike[str] | Mapping[str, Any] | OpenAPI) -> OpenAPI:
        """Read a description from a file, a parsed document, or pass one through."""
        if isinstance(source, OpenAPI):
            return source
        if isinstance(source, Mapping):
            return cls.from_document(source)
        try:
            content = Path(source).read_bytes()
        except OSError as exc:
            raise ConfigurationError(
                f"cannot read the OpenAPI description {source}: {exc.strerror or exc}"
            ) from exc
        return cls.parse(content)

    def to_index(self) -> dict[str, Any]:
        """A compact JSON-serialisable form holding only what calls need."""
        return {
            "socialreaper_index": 1,
            "title": self.title,
            "version": self.version,
            "server": self.server,
            "operations": {name: op.to_index() for name, op in self._operations.items()},
        }

    def operation(self, name: str) -> Operation:
        """Find an operation by id, forgiving case and punctuation.

        :raises ConfigurationError: If there is none, with the closest ids.
        """
        found = self._operations.get(name)
        if found is None:
            actual = self._loose.get(_loose(name))
            found = self._operations.get(actual) if actual else None
        if found is None:
            close = difflib.get_close_matches(name, list(self._operations), n=5, cutoff=0.4)
            hint = f"; closest: {', '.join(close)}" if close else ""
            raise ConfigurationError(f"no operation called {name!r}{hint}")
        return found

    def find(self, text: str = "", *, method: str | None = "GET") -> list[Operation]:
        """Operations whose id, path or summary contains ``text``.

        Only ``GET`` operations by default; pass ``method=None`` for all.
        """
        needle = text.lower()
        return [
            op
            for op in self
            if (method is None or op.method == method.upper())
            and (
                needle in op.id.lower() or needle in op.path.lower() or needle in op.summary.lower()
            )
        ]


def cache_dir() -> Path:
    """Where downloaded descriptions are kept between runs.

    ``SOCIALREAPER_CACHE_DIR`` overrides the platform's usual cache location.
    """
    override = os.environ.get("SOCIALREAPER_CACHE_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "socialreaper"


def _cache_path(url: str) -> Path:
    digest = hashlib.sha256(url.encode()).hexdigest()[:16]
    return cache_dir() / "openapi" / f"{digest}.json"


def read_cache(url: str, *, max_age: float = CACHE_SECONDS) -> OpenAPI | None:
    """A cached description for ``url``, if there is a fresh one."""
    path = _cache_path(url)
    try:
        if time.time() - path.stat().st_mtime > max_age:
            return None
        return OpenAPI.from_document(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError):
        return None


def write_cache(url: str, spec: OpenAPI) -> None:
    """Keep a description for next time. Failing to is not an error."""
    path = _cache_path(url)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(spec.to_index()), encoding="utf-8")
    except OSError:
        pass
