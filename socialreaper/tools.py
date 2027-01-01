"""Helpers for saving what a query returns.

Items come back from the APIs as nested JSON objects. :func:`get` reads one
value out of one, :func:`flatten` turns one into a single-level dictionary,
and the writers save a stream of them as CSV, JSON Lines or JSON::

    from socialreaper.tools import write_csv

    write_csv(client.channel("@YouTube").videos(limit=50), "videos.csv")

The writer classes take one item at a time, which suits ``async for`` loops
and long collections that should reach the disk as they go.
"""

from __future__ import annotations

import codecs
import contextlib
import csv
import io
import json
import logging
import math
import os
import tempfile
from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx2

from .client import Client
from .exceptions import ConfigurationError, NetworkError, ResponseError
from .files import LateFile, check_writable, ends_line, is_special, replacing
from .http import Headers, Request, Response, url_problem
from .query import AsyncQueryIterator, QueryIterator
from .util import get

if TYPE_CHECKING:
    from types import TracebackType
    from typing import Self

    from .query import _CheckpointFile

__all__ = [
    "CsvWriter",
    "JsonlWriter",
    "download",
    "flatten",
    "get",
    "write_csv",
    "write_json",
    "write_jsonl",
]

StrPath = str | os.PathLike[str]

log = logging.getLogger("socialreaper")

_MISSING = object()


def flatten(
    dictionary: Mapping[str, Any],
    parent_key: str | bool | None = None,
    separator: str = ".",
    *,
    lists: bool = True,
) -> dict[str, Any]:
    """Turn a nested dictionary into a flat one.

    Keys of nested dictionaries are joined with ``separator``, and list items
    are keyed by their position: ``{"a": {"b": [1, 2]}}`` becomes
    ``{"a.b.0": 1, "a.b.1": 2}``. With ``lists=False``, a list is kept as it
    is, with whatever it holds: ``{"a.b": [1, 2]}``.

    :param dictionary: The dictionary to flatten.
    :param parent_key: A prefix for every key.
    :param separator: The string placed between joined keys.
    :param lists: Flatten lists as well as dictionaries.
    """
    prefix = f"{parent_key}{separator}" if parent_key else ""
    flat: dict[str, Any] = {}
    for key, value in dictionary.items():
        name = f"{prefix}{key}"
        if isinstance(value, Mapping):
            flat.update(flatten(value, name, separator, lists=lists))
        elif lists and isinstance(value, (list, tuple)):
            numbered = {str(position): item for position, item in enumerate(value)}
            flat.update(flatten(numbered, name, separator))
        else:
            flat[name] = value
    return flat


class _Checkpointed:
    """The checkpoint of a resumable query, for a writer that keeps its files in step with it.

    Whatever stops a run, the next one goes on after the last item that both the
    checkpoint file and the writer's files have.
    """

    def __init__(
        self, iterator: QueryIterator[Any] | AsyncQueryIterator[Any], file: _CheckpointFile
    ) -> None:
        self.iterator = iterator
        self.file = file
        #: Whether earlier runs collected items.
        self.continues = file.before + iterator._handled[1] > 0
        output = file.written.get("output") or {}
        self._path: str | None = output.get("path")
        #: How long the last run left the output, or ``None`` if it was still to be written.
        self.size: int | None = output.get("size")
        #: The same of the items that wait beside the checkpoint file.
        self.rows: int | None = file.written.get("rows")

    def has_items_in(self, path: Path, *, append: bool, cut: bool) -> bool:
        """Whether ``path`` is there and is what the earlier runs wrote.

        :param append: Whether the caller wants to add to what something else wrote.
        :param cut: Whether to take off what a run wrote before it was killed.
        :raises ConfigurationError: If something else has changed the file since, or
            wrote it. The query could not tell that from its own items.
        """
        if append and not self.continues:
            raise ConfigurationError(
                f"a query with a checkpoint file needs an output file of its own, so it cannot "
                f"add to {path}. Leave out append=True: a run that continues adds to the file by "
                "itself."
            )
        same = self._path == os.path.realpath(path)
        if not self.continues or not path.exists() or (same and self.size is None):
            return False
        if path.stat().st_size != self.size and not (
            same and cut and self.cut_back(path, self.size)
        ):
            raise self.changed(path)
        return True

    def cut_back(self, path: Path, size: int | None) -> bool:
        """Whether ``path`` ends at ``size``, after taking off what a run that was killed added."""
        there = path.stat().st_size if path.is_file() else None
        if size is None or there is None or there < size:
            return False
        if there > size:
            with path.open("rb") as file:
                file.seek(max(0, size - 1))
                if self.file.ended is not None or (size and file.read(1) != b"\n"):
                    return False
            os.truncate(path, size)
            log.warning(
                "%s: took off the last %s bytes, which a run wrote after its last checkpoint and "
                "before it was killed. This run collects those items again.",
                path,
                f"{there - size:,}",
            )
        return True

    def changed(self, path: Path) -> ConfigurationError:
        return ConfigurationError(
            f"{path} is not as the last run with {self.file.path} left it. Put it back as it was, "
            f"write to another file, or delete {self.file.path} to start again."
        )


def _checkpointed(
    iterator: Iterator[Any] | QueryIterator[Any] | AsyncQueryIterator[Any] | None,
) -> _Checkpointed | None:
    if not isinstance(iterator, (QueryIterator, AsyncQueryIterator)) or iterator._file is None:
        return None
    if iterator._output is not None:
        raise ConfigurationError("the iterator has a writer already; close that one first")
    return _Checkpointed(iterator, iterator._file)


def _refuse_the_rest(
    path: Path, iterator: QueryIterator[Any] | AsyncQueryIterator[Any] | None, adding: str
) -> None:
    """Refuse to replace what is in ``path`` with what a query from ``resume()`` still gives.

    :param adding: How the writer adds to a file instead, for the error, if it can.
    """
    if iterator is None or iterator._file is not None or iterator._began[0] is None:
        return
    if path.is_file() and path.stat().st_size:
        raise ConfigurationError(
            f"{path} has something in it, and a query from resume() gives only the items after "
            f"its checkpoint, which would replace it. {adding}Write them to another file, or use "
            "resumable(), which adds to its file by itself."
        )


def _in_utf_8(path: Path, encoding: str) -> None:
    """Refuse to add to ``path`` in any encoding but UTF-8."""
    if codecs.lookup(encoding).name not in ("utf-8", "utf-8-sig"):
        raise ConfigurationError(f"{path} can only be added to in UTF-8, not in {encoding}")


class _Writer:
    """What the writers share: a file with a line for each item, in step with a checkpoint."""

    #: The file that gets the lines.
    _lines: LateFile
    #: Whether an earlier run finished the query, so that the output is as it is to be.
    _done = False
    #: How to add to a file, for an error that says so.
    _adding = "Give append=True to add them. "

    def __init__(self, path: StrPath, checkpoint: _Checkpointed | None) -> None:
        self.path = Path(path)
        self.count = 0
        self._closed = False
        self._checkpoint = checkpoint
        # As of the last checkpoint, the size of the lines, the number of items in them and
        # the number that the iterator counted.
        self._marked: tuple[int | None, int, int] = (None, 0, 0)

    def _tie(self) -> None:
        """Have the checkpoint file say how far the files go, from now on."""
        if self._checkpoint is not None:
            self._checkpoint.iterator._output = self
            self._mark()
            self._checkpoint.iterator._save()

    def _untie(self) -> None:
        """Save the last checkpoint, now that the files are complete."""
        if self._checkpoint is not None:
            self._mark()
            self._checkpoint.iterator._save_last()
            self._checkpoint.iterator._output = None

    def _mark(self) -> None:
        items = 0 if self._checkpoint is None else self._checkpoint.iterator._handled[1]
        self._marked = (self._lines.size, self.count, items)

    def _written(self) -> dict[str, Any]:
        raise NotImplementedError

    def _settle(self, *, failed: bool) -> None:
        """Bring the lines and the checkpoint together when the loop is over.

        After a failure in the loop, the item that it was on comes again, so its
        lines are taken off.
        """
        if self._checkpoint is None:
            return
        iterator = self._checkpoint.iterator
        size, count, items = self._marked
        if failed:
            # An interrupt can come when the iterator has counted an item and this has not.
            if iterator._handled[1] == items:
                self._lines.cut(size or 0)
                self.count = count
            iterator._go_back()
        elif count != self.count:
            iterator._handle(iterator.checkpoint, iterator._items)

    def _end(self, *, failed: bool) -> bool:
        """Close, and say whether the output is as it was.

        :param failed: Whether an error stopped the loop. An output already there
            stays if that was before the first item.
        """
        raise NotImplementedError

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._end(failed=exc_type is not None)


class JsonlWriter(_Writer):
    """Writes items to a JSON Lines file, one JSON object per line.

    Each item is written as it arrives, so a collection that stops half way
    keeps what it had. An item that cannot be written whole, for example
    because the disk is full, is taken off the file again.

    A file already at ``path`` is replaced at the first item, or when the
    writer closes without one. An exception that leaves a ``with`` block
    before the first item leaves the file as it was. A path that cannot be
    written is an error at once.

    Give the iterator of a :meth:`~socialreaper.Query.resumable` query as
    ``iterator``, and its checkpoint file says how long this file is. A run
    that continues then adds to the file, and neither repeats an item nor
    leaves one out, even if the last run was killed::

        iterator = iter(query.resumable("posts.checkpoint"))
        with JsonlWriter("posts.jsonl", iterator=iterator) as out:
            for post in iterator:
                out.write(post)

    If something else has changed the file since the last run, that is a
    :class:`~socialreaper.ConfigurationError` at once. So is a query from
    :meth:`~socialreaper.Query.resume` for a file with something in it,
    unless ``append`` is given, since it has only the items after its
    checkpoint. :func:`write_jsonl` does all this by itself.

    :param path: The file to write.
    :param append: Add to an existing file instead of replacing it, in UTF-8.
        What is in the file is not looked at, but the first item starts a line.
    :param encoding: Text encoding of the file.
    :param iterator: The iterator of a resumable query whose items are
        written here, synchronous or asynchronous.
    """

    def __init__(
        self,
        path: StrPath,
        *,
        append: bool = False,
        encoding: str = "utf-8",
        iterator: QueryIterator[Any] | AsyncQueryIterator[Any] | None = None,
    ) -> None:
        # What goes into a pipe has no length, and the iterator saves by itself.
        super().__init__(path, None if is_special(Path(path)) else _checkpointed(iterator))
        self._encoding = encoding
        check_writable(self.path)
        if not append:
            _refuse_the_rest(self.path, iterator, self._adding)
        if append or self._checkpoint is not None:
            _in_utf_8(self.path, encoding)
        if self._checkpoint is not None and self._checkpoint.iterator._finished:
            self._done, self._checkpoint = True, None
        elif self._checkpoint is not None:
            append = self._checkpoint.has_items_in(self.path, append=append, cut=True)
        self._lines = LateFile(self.path, append=append, encoding=encoding)
        self._tie()

    def _written(self) -> dict[str, Any]:
        size = self._marked[0]
        if size is None and self._checkpoint is not None and self._checkpoint.continues:
            # Nothing is here yet, and what the earlier runs wrote may be somewhere else.
            return self._checkpoint.file.written
        return {"output": {"path": os.path.realpath(self.path), "size": size}}

    def write(self, item: Any) -> None:
        """Write one item.

        Text that the file's encoding cannot hold, such as half of an emoji
        that an API cut off, is written as JSON escapes for that item.
        """
        if self._closed:
            raise ValueError("the writer is closed")
        self._lines.write(self._text(item) + "\n")
        self.count += 1

    def _text(self, item: Any) -> str:
        return _json_text(item, encoding=self._encoding)

    def close(self) -> None:
        """Close the file. If no item was written, this empties it, unless it was to add to it."""
        self._end(failed=False)

    def _end(self, *, failed: bool) -> bool:
        if self._closed:
            return False
        self._closed = True
        self._settle(failed=failed)
        kept = not self.count and (failed or self._done) and self._lines.leave()
        if not kept:
            self._lines.close()
        self._untie()
        return kept


class _MadeAtEnd(_Writer):
    """Writes a file that can only be made once all of its items are there.

    Until then they wait in a JSON Lines file. For a resumable query that is a
    file beside its checkpoint file, which every run adds to, and each run
    makes the whole output from it again. Otherwise it is one in the temporary
    directory, which only its owner can read, and it is deleted once the
    output is written.
    """

    #: What the errors call the items.
    _what = "rows"

    def __init__(
        self,
        path: StrPath,
        *,
        append: bool,
        encoding: str,
        iterator: QueryIterator[Any] | AsyncQueryIterator[Any] | None,
    ) -> None:
        super().__init__(path, _checkpointed(iterator))
        self._encoding = encoding
        if not append:
            _refuse_the_rest(self.path, iterator, self._adding)
        self._special = self._open_special()
        # Whether the output has rows already, which stay.
        self._adds = (
            append
            and self._checkpoint is None
            and self._special is None
            and self._can_be_added_to()
        )
        # The size of the output, or ``None`` if it is still to be made.
        self._size: int | None = None
        checkpoint = self._checkpoint
        if checkpoint is not None and self._special is not None:
            # Nothing is in the output before the end.
            checkpoint.file.every = math.inf
        elif checkpoint is not None:
            self._done = (
                checkpoint.iterator._finished
                and checkpoint.size is not None
                and checkpoint.file.output_is_made
            )
        self._temporary = checkpoint is None or self._done or self._special is not None
        if self._done:
            self._checkpoint = None
        if checkpoint is None or self._temporary:
            descriptor, name = tempfile.mkstemp(prefix="socialreaper-", suffix=".jsonl")
            os.close(descriptor)
            self._lines = LateFile(Path(name))
        else:
            rows = Path(f"{checkpoint.file.path}.rows.jsonl")
            check_writable(rows)
            if checkpoint.has_items_in(self.path, append=append, cut=False):
                self._size = checkpoint.size
            continues = checkpoint.continues and checkpoint.rows is not None
            if continues and not checkpoint.cut_back(rows, checkpoint.rows):
                raise checkpoint.changed(rows)
            self._lines = LateFile(rows, append=continues)
        self._earlier = bool(self._lines.size)
        self._tie()

    def _open_special(self) -> IO[str] | None:
        """Open a pipe or a device now, as it has nothing to keep, and check that a file can be written."""
        check_writable(self.path)
        if is_special(self.path):
            return self.path.open(
                "w", encoding=self._encoding, errors="backslashreplace", newline=""
            )
        return None

    def _can_be_added_to(self) -> bool:
        return False

    def _written(self) -> dict[str, Any]:
        if self._temporary:
            return {}
        output = {"path": os.path.realpath(self.path), "size": self._size}
        return {"output": output, "rows": self._marked[0]}

    def _add(self, line: str) -> None:
        """Have an item wait.

        :raises OSError: If there is no room for it, about the file that it was to wait in.
        """
        if self._closed:
            raise ValueError("the writer is closed")
        try:
            self._lines.write(line + "\n")
        except OSError as exc:
            advice = "; TMPDIR can name another directory" if self._temporary else ""
            raise OSError(
                exc.errno,
                f"{exc.strerror} (the {self._what} for {self.path} wait there until it is "
                f"written{advice})",
                str(self._lines.path),
            ) from exc
        self.count += 1

    def _items(self) -> Generator[Any]:
        """What has been written. Close it, as Windows deletes no file that is open."""
        with self._lines.path.open("rb") as lines:
            yield from map(json.loads, lines)

    def close(self) -> None:
        """Write the file, then save the last checkpoint of the ``iterator``.

        :raises OSError: If the file cannot be written. The error says where
            the items are instead.
        """
        self._end(failed=False)

    def _end(self, *, failed: bool) -> bool:
        if self._closed:
            return False
        self._closed = True
        self._settle(failed=failed)
        self._lines.close()
        kept = not self.count and (self._done or (failed and not self._earlier))
        try:
            if not kept:
                self._make()
            elif self._special is not None:
                self._special.close()
        except BaseException:
            if not self._temporary:
                # The next run has the items, and only makes the output.
                self._size = None
                with contextlib.suppress(OSError):
                    self._untie()
            raise
        if self._temporary:
            self._lines.path.unlink()
        self._untie()
        return kept and self._special is None

    def _make(self) -> None:
        try:
            if self._adds:
                self._add_to_output()
            elif self._special is not None:
                with contextlib.closing(self._special) as file:
                    self._fill(file)
            else:
                self._replace_output()
        except BrokenPipeError:
            # Whatever reads the pipe has had enough.
            self._lines.path.unlink()
            raise
        except BaseException as exc:
            if not self._lines.size:
                if self._temporary:
                    self._lines.path.unlink()
                raise
            where = f"the {self._what} are in {self._lines.path}"
            if isinstance(exc, OSError) and exc.strerror:
                # The checkpoint file can be what has no room.
                name = exc.filename or str(self.path)
                raise OSError(exc.errno, f"{exc.strerror} ({where})", name) from exc
            exc.add_note(f"{self.path} was not written, and {where}")
            raise

    def _replace_output(self) -> None:
        with replacing(
            self.path, encoding=self._encoding, errors="backslashreplace", newline=""
        ) as file:
            self._fill(file)
            if self._checkpoint is not None:
                # A run that is killed from here on may or may not have replaced the output.
                self._size = None
                self._mark()
                self._checkpoint.iterator._save_last()
        self._size = self.path.stat().st_size

    def _add_to_output(self) -> None:
        size = self.path.stat().st_size
        try:
            with self.path.open(
                "a", encoding="utf-8", errors="backslashreplace", newline=""
            ) as file:
                if self.count and not ends_line(self.path):
                    file.write("\n")
                self._fill(file)
        except BaseException:
            os.truncate(self.path, size)
            raise

    def _fill(self, file: IO[str]) -> None:
        """Write what the output is to hold, or what goes at its end if it ``_adds``."""
        raise NotImplementedError


class CsvWriter(_MadeAtEnd):
    """Writes items to a CSV file, one row per item.

    The columns of a CSV file must be known before its first row, but items
    from an API do not all have the same keys. So the items are kept in a
    temporary file as they arrive, and the CSV is written by :meth:`close`,
    once every key has been seen. The temporary file keeps memory use flat
    however many items there are.

    An exception that leaves a ``with`` block after some items writes those
    items. One that leaves it before the first item leaves a file already at
    ``path`` as it was. A path that cannot be written is an error at once.

    If the CSV cannot be written at the end, for example because the disk is
    full, a file already at ``path`` stays as it was. The error names the
    temporary file, which only its owner can read. It is JSON Lines and has
    the items as they were given.

    Text that ``encoding`` cannot hold, such as half of an emoji that an API
    cut off, is written as a backslash escape like ``\\ud83d``.

    A list goes into one cell as JSON, whatever it holds, so the columns do
    not depend on how long the lists of the items are. A dictionary becomes a
    column for each of its values, or one cell of JSON with ``fields`` or
    without ``flat``.

    Give the iterator of a :meth:`~socialreaper.Query.resumable` query as
    ``iterator``, and the items are kept in a file beside its checkpoint file
    instead, such as ``posts.checkpoint.rows.jsonl``. Each run adds to that
    file and makes the whole CSV from it again, so none are lost if a run is
    killed::

        iterator = iter(query.resumable("posts.checkpoint"))
        with CsvWriter("posts.csv", iterator=iterator) as out:
            for post in iterator:
                out.write(post)

    If something else has changed the CSV since the last run, that is a
    :class:`~socialreaper.ConfigurationError` at once, and it stays as it is.
    So is a query from :meth:`~socialreaper.Query.resume` for a file with
    something in it, unless ``append`` is given, since it has only the items
    after its checkpoint. :func:`write_csv` does all this by itself.

    :param path: The file to write.
    :param fields: The columns, in order, each a key of the item or a path
        into it as :func:`get` takes it, with ``separator`` between keys:
        ``["id", "snippet.title", "snippet.tags"]``. A number in a path is a
        position in a list, such as ``"snippet.tags.0"``. Other keys are left
        out. A path that no item written had is logged as a warning when the
        writer closes.
    :param append: Add to an existing file instead of replacing it, in UTF-8.
        That needs ``fields``, and the file has to start with the header that
        they give. The rest of it is not looked at.
    :param flat: Without ``fields``, flatten the dictionaries in each item, as
        :func:`flatten` does with ``lists=False``.
    :param separator: The separator :func:`flatten` uses, and that ``fields``
        has between keys.
    :param headers: Write the header row, or look for it with ``append``.
    :param encoding: Text encoding of the file.
    :param iterator: The iterator of a resumable query whose items are
        written here, synchronous or asynchronous.
    """

    _adding = "Give append=True and fields to add them. "

    def __init__(
        self,
        path: StrPath,
        *,
        fields: Sequence[str] | None = None,
        append: bool = False,
        flat: bool = True,
        separator: str = ".",
        headers: bool = True,
        encoding: str = "utf-8",
        iterator: QueryIterator[Any] | AsyncQueryIterator[Any] | None = None,
    ) -> None:
        self._fixed = list(dict.fromkeys(fields)) if fields is not None else None
        self._found: set[str] = set()
        self._flat = flat
        self._separator = separator
        self._headers = headers
        super().__init__(path, append=append, encoding=encoding, iterator=iterator)

    def _can_be_added_to(self) -> bool:
        """Whether there are rows to add to.

        :raises ConfigurationError: If the new rows would not fit under the header.
        """
        _in_utf_8(self.path, self._encoding)
        if self._fixed is None:
            raise ConfigurationError(
                f"adding to {self.path} needs fields, since the columns have to be known before "
                "the first item"
            )
        if not self.path.is_file() or not self.path.stat().st_size:
            return False
        if self._headers:
            text = io.StringIO(newline="")
            self._rows(text, self._fixed).writeheader()
            header = text.getvalue().encode(self._encoding)
            with self.path.open("rb") as file:
                if file.read(len(header)) != header:
                    raise ConfigurationError(
                        f"{self.path} does not start with the header {text.getvalue().strip()!r}, "
                        "so no rows can be added to it; write to another file"
                    )
        return True

    def write(self, item: Mapping[str, Any]) -> None:
        """Add one row."""
        self._add(_json_text(dict(item), default=_as_json))

    def _row(self, item: dict[str, Any]) -> dict[str, Any]:
        if self._fixed is not None:
            row: dict[str, Any] = {}
            for field in self._fixed:
                value = get(item, field, _MISSING, separator=self._separator)
                if value is not _MISSING:
                    row[field] = value
            self._found.update(row)
        else:
            row = flatten(item, separator=self._separator, lists=False) if self._flat else item
        return {key: _cell(value) for key, value in row.items()}

    def _rows(self, file: IO[str], columns: list[str]) -> csv.DictWriter[str]:
        return csv.DictWriter(
            file, fieldnames=columns, restval="", extrasaction="ignore", lineterminator="\n"
        )

    def _fill(self, file: IO[str]) -> None:
        columns = self._fixed
        if columns is None:
            # In the order that the items have them.
            with contextlib.closing(self._items()) as items:
                columns = list(dict.fromkeys(key for item in items for key in self._row(item)))
        rows = self._rows(file, columns)
        if self._headers and not self._adds:
            rows.writeheader()
        with contextlib.closing(self._items()) as items:
            rows.writerows(map(self._row, items))

    def _end(self, *, failed: bool) -> bool:
        kept = super()._end(failed=failed)
        if self.count:
            for field in self._fixed or ():
                if field not in self._found:
                    log.warning(
                        "%s: no item written had anything at %s; check the path", self.path, field
                    )
        return kept


class _ArrayWriter(_MadeAtEnd):
    """Writes items to a file as one JSON array."""

    _what = "items"
    _adding = ""

    def __init__(
        self, path: StrPath, *, indent: int | None, iterator: QueryIterator[Any] | None
    ) -> None:
        super().__init__(path, append=False, encoding="utf-8", iterator=iterator)
        self._indent = indent

    def write(self, item: Any) -> None:
        self._add(_json_text(item))

    def _fill(self, file: IO[str]) -> None:
        start, between, end, margin = "[", ", ", "]", "\n"
        if self._indent is not None:
            margin += " " * self._indent
            start, between, end = f"[{margin}", f",{margin}", "\n]"
        with contextlib.closing(self._items()) as items:
            for item in items:
                file.write(start + _json_text(item, self._indent).replace("\n", margin))
                start = between
        # Without items, there is nothing between the brackets.
        file.write(("[]" if start != between else end) + "\n")


def write_csv(
    items: Iterable[Mapping[str, Any]],
    path: StrPath,
    *,
    fields: Sequence[str] | None = None,
    append: bool = False,
    flat: bool = True,
    separator: str = ".",
    headers: bool = True,
    encoding: str = "utf-8",
) -> int:
    """Write items to a CSV file and return how many rows were written.

    ``items`` can be a query, which is collected as it is written. If it
    fails after some items, those are written, and if it fails before the
    first, a file already at ``path`` stays as it was. A
    :meth:`~socialreaper.Query.resumable` query that is continuing makes the
    file again with the items of every run. See :class:`CsvWriter` for the
    parameters.
    """
    iterator = iter(items)
    with CsvWriter(
        path,
        fields=fields,
        append=append,
        flat=flat,
        separator=separator,
        headers=headers,
        encoding=encoding,
        iterator=iterator if isinstance(iterator, QueryIterator) else None,
    ) as writer:
        for item in iterator:
            writer.write(item)
    return writer.count


def write_jsonl(items: Iterable[Any], path: StrPath, *, append: bool = False) -> int:
    """Write items to a JSON Lines file and return how many were written.

    If ``items`` is a query that fails before its first item, a file already
    at ``path`` stays as it was. A :meth:`~socialreaper.Query.resumable`
    query that is continuing an earlier run adds to the file. See
    :class:`JsonlWriter`.
    """
    iterator = iter(items)
    tied = iterator if isinstance(iterator, QueryIterator) else None
    with JsonlWriter(path, append=append, iterator=tied) as writer:
        for item in iterator:
            writer.write(item)
    return writer.count


def write_json(items: Iterable[Any], path: StrPath, *, indent: int | None = 2) -> int:
    """Write items to a file as one JSON array and return how many were written.

    The file is written when the items run out, or when collecting them fails,
    with what was collected. If that is nothing, a file already at ``path``
    stays as it was. Until then the items wait in a temporary file, or in one
    beside the checkpoint file of a :meth:`~socialreaper.Query.resumable`
    query, as for :class:`CsvWriter`. A query from
    :meth:`~socialreaper.Query.resume` is refused if the file has something in
    it, since it has only the items after its checkpoint. If the file cannot be written, for
    example because the disk is full, the error says where they are.
    """
    iterator = iter(items)
    tied = iterator if isinstance(iterator, QueryIterator) else None
    with _ArrayWriter(path, indent=indent, iterator=tied) as writer:
        for item in iterator:
            writer.write(item)
    return writer.count


def _cell(value: Any) -> Any:
    """``value`` as a CSV cell holds it: lists and dictionaries as JSON."""
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _as_json(value: Any) -> Any:
    """What stands for ``value`` in a cell if JSON has nothing for it, such as a date."""
    return dict(value) if isinstance(value, Mapping) else str(value)


def _json_text(
    item: Any,
    indent: int | None = None,
    *,
    encoding: str = "utf-8",
    default: Callable[[Any], Any] | None = None,
) -> str:
    """JSON for one item, with escapes for any text that ``encoding`` cannot hold."""
    text = json.dumps(item, indent=indent, ensure_ascii=False, default=default)
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return json.dumps(item, indent=indent, default=default)
    return text


def download(url: str, path: StrPath, *, timeout: float = 60.0) -> Path:
    """Download a file, such as an image or video an item links to.

    The file is written to a temporary file beside ``path``, which takes its
    place once the whole file has arrived. A download that fails part way
    leaves no partial file, and a file already at ``path`` stays as it was.

    No client sends the request, so there are no retries, rate limits or
    client proxy settings. httpx2 still reads proxy environment variables
    such as ``HTTPS_PROXY``.

    :param url: The address of the file.
    :param path: Where to save it. Missing directories are created.
    :param timeout: Seconds to wait for the server.
    :return: The path written.
    :raises ApiError: If the server answers with anything but 200. The class goes
        by the status, as for any request: :class:`~socialreaper.NotFoundError`
        for a file that is gone, :class:`~socialreaper.RateLimitError` with its
        ``retry_after`` for a 429, :class:`~socialreaper.ServerError` for a 503.
    :raises ConfigurationError: If the URL is malformed, has no host or has a password in
        it.
    :raises NetworkError: If the file did not arrive whole, or the server redirected to a
        URL that is malformed or has a password in it.

    These errors name the URL without its query, which can have a token in it.
    """
    target = Path(path)
    if problem := url_problem(url):
        raise ConfigurationError(f"the URL {problem}")
    if not urlsplit(url).hostname:
        raise ConfigurationError("the URL has no host, or no scheme in front of the host")
    named = Request.get(url.partition("?")[0])

    def check(request: httpx2.Request) -> None:
        if problem := url_problem(str(request.url)):
            raise httpx2.InvalidURL(f"redirected to a URL that {problem}")

    try:
        with (
            httpx2.Client(
                follow_redirects=True, timeout=timeout, event_hooks={"request": [check]}
            ) as client,
            client.stream("GET", url) as response,
        ):
            if response.status_code != 200:
                headers = Headers(response.headers.multi_items())
                answer = Response(response.status_code, headers, b"", named)
                kind = ResponseError if response.status_code < 400 else None
                raise Client()._failure(answer, kind, message="the download failed")
            with replacing(target, "wb") as file:
                for chunk in response.iter_bytes():
                    file.write(chunk)
    except (httpx2.HTTPError, httpx2.InvalidURL) as exc:
        raise NetworkError(f"{type(exc).__name__}: {exc}", request=named) from exc
    return target
