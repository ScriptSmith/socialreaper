"""Reading credentials from the environment.

Every credential has an environment variable named
``SOCIALREAPER_<PLATFORM>_<FIELD>``, for example
``SOCIALREAPER_YOUTUBE_API_KEY`` for ``YouTube(api_key=...)``. Each client's
``from_env()`` reads its own, from the environment and from a ``.env`` file.
"""

from __future__ import annotations

import inspect
import os
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .exceptions import ConfigurationError, _CredentialsError
from .util import _signature

if TYPE_CHECKING:
    from .client import Client

__all__ = [
    "ENV_PREFIX",
    "env_name",
    "environment",
    "from_env",
    "load_env_file",
    "parse_env_file",
]

ENV_PREFIX = "SOCIALREAPER"


def env_name(platform: str, field: str) -> str:
    """The environment variable for one credential of one platform."""
    return f"{ENV_PREFIX}_{platform}_{field}".upper()


def parse_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Read ``KEY=VALUE`` lines from a file.

    Blank lines and lines starting with ``#`` are ignored, a leading
    ``export`` is allowed, values may be wrapped in single or double quotes,
    and a `` #`` after a value starts a comment.
    """
    values: dict[str, str] = {}
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        name = name.strip().removeprefix("export ").strip()
        value = value.strip()
        quote = value[:1]
        if quote in ('"', "'") and quote in value[1:]:
            value = value[1 : value.index(quote, 1)]
        elif " #" in value:
            value = value.split(" #", 1)[0].rstrip()
        if name:
            values[name] = value
    return values


def load_env_file(
    path: str | os.PathLike[str] = ".env", *, override: bool = False
) -> dict[str, str]:
    """Load a ``.env`` file into ``os.environ`` and return what it held.

    Variables already set in the environment win unless ``override`` is true.
    A missing file is not an error.
    """
    if not Path(path).is_file():
        return {}
    values = parse_env_file(path)
    for name, value in values.items():
        if override or name not in os.environ:
            os.environ[name] = value
    return values


def environment(
    env_file: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The variables to read credentials from: a ``.env`` file under the environment.

    Without ``env_file``, ``./.env`` is read if it exists, unless ``environ``
    is given. Values in the environment (or ``environ``) win over the file's,
    except empty ones: a variable that is set to nothing, as CI sets one for
    a secret it does not have, leaves the file's value in place. Nothing is
    written to ``os.environ``.

    :raises ConfigurationError: If ``env_file`` names a file that does not exist.
    """
    source = dict(os.environ if environ is None else environ)
    if env_file is not None:
        path = Path(env_file).expanduser()
        if not path.is_file():
            raise ConfigurationError(f"there is no env file at {path}")
    elif environ is None and Path(".env").is_file():
        path = Path(".env")
    else:
        return source
    found = parse_env_file(path)
    kept = {name: value for name, value in source.items() if value.strip() or name not in found}
    return {**found, **kept}


def from_env(
    cls: type[Client],
    environ: Mapping[str, str] | None = None,
    *,
    given: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect the constructor arguments of a client class from the environment.

    Values lose the whitespace around them, such as the line break at the
    end of a secret read from a file.

    :param given: Arguments the caller passes as well. A required variable
        is not missing when one of these supplies its value.
    :raises ConfigurationError: If a required variable is unset or empty and
        ``given`` does not supply it.
    """
    source = os.environ if environ is None else environ
    supplied = {name for name, value in (given or {}).items() if value is not None and value != ""}
    signature = _signature(cls.__init__)
    found: dict[str, Any] = {}
    missing: list[str] = []
    for field in cls.env:
        variable = env_name(cls.name, field)
        value = (source.get(variable) or "").strip()
        if value:
            found[field] = value
            continue
        parameter = signature.parameters.get(field)
        required = parameter is None or parameter.default is inspect.Parameter.empty
        if required and field not in supplied:
            missing.append(variable)
    if missing:
        raise _CredentialsError(
            f"{cls.title or cls.__name__} needs {' and '.join(missing)} to be set in the "
            "environment or in a .env file"
        )
    return found
