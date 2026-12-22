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
import json
import logging
import os
import re
import tempfile
from collections.abc import Generator, Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

import httpx

from .exceptions import ConfigurationError, NetworkError
from .files import check_writable, end_of, is_special, last_lines, replacing
from .http import Request, url_problem
from .query import AsyncQueryIterator, Query, QueryIterator
from .util import get

if TYPE_CHECKING:
    from types import TracebackType
    from typing import Self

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

#: The strings and brackets in JSON. The group is empty for a string without an end.
_STRING_OR_BRACKET = re.compile(r'"(?:[^"\\]|\\.)*+("?)|[\[\]{}]', re.DOTALL)
#: What finishes a string in JSON, or a key, that was cut off at any place.
_STRING_ENDS = [
    escape + '"' + value for escape in ("", "\\", "0", "00", "000", "0000") for value in ("", ": 0")
]
#: The same for anything else, but for the brackets that close it.
_OTHER_ENDS = ["", "0", ": 0", '"": 0'] + [
    word[length:]
    for word in ("true", "false", "null", "NaN", "Infinity")
    for length in range(1, len(word))
]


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


class LateFile:
    """A text file that is opened, and so replaced, when it is first written to or closed.

    Until then a file already at the path stays as it was, and :meth:`leave`
    keeps it after a failure. That the path can be written is checked at
    once, without changing or creating a file there.
    """

    def __init__(
        self, path: Path, *, append: bool, encoding: str, newline: str | None = None
    ) -> None:
        self._path = path
        self._append = append
        self._encoding = encoding
        self._newline = newline or os.linesep
        self._start = ""
        self._file: IO[bytes] | None = None
        self._special = is_special(path)
        check_writable(path)
        if self._special:
            # A pipe or a device holds nothing to keep, and whatever reads a
            # pipe would take a file closed after a check for its end.
            self._open()

    def _open(self) -> IO[bytes]:
        if self._file is None:
            Path(os.path.realpath(self._path)).parent.mkdir(parents=True, exist_ok=True)
            if self._append and not self._special:
                self._encoding, starts_a_line = end_of(self._path, self._encoding)
                self._start = "" if starts_a_line else "\n"
            self._encoder = codecs.getincrementalencoder(self._encoding)()
            # Without a buffer, text is in the file or its write has failed. A
            # buffer would keep the rest of it and write that when it is closed.
            self._file = self._path.open("ab" if self._append else "wb", buffering=0)
        return self._file

    def write(self, text: str) -> None:
        """Add ``text``, or leave the file with what was in it before."""
        file = self._open()
        state = self._encoder.getstate()
        size = 0 if self._special else file.seek(0, os.SEEK_END)
        try:
            text = (self._start + text).replace("\n", self._newline)
            rest = memoryview(self._encoder.encode(text))
            while rest:
                rest = rest[file.write(rest) :]
        except BaseException:
            self._encoder.setstate(state)
            if not self._special:
                with contextlib.suppress(OSError):
                    file.truncate(size)
            raise
        self._start = ""

    def flush(self) -> None:
        """Do nothing, as no text waits to be written."""

    def isatty(self) -> bool:
        return self._file is not None and self._file.isatty()

    def close(self) -> None:
        """Close the file, which is empty if nothing was written, or as it was with ``append``."""
        self._open().close()

    def leave(self) -> bool:
        """Close without writing, and say whether the file is as it was."""
        if self._file is None:
            return True
        self._file.close()
        return False


class JsonlWriter:
    """Writes items to a JSON Lines file, one JSON object per line.

    Each item is written as it arrives, so a collection that stops half way
    keeps what it had, and ``append=True`` adds to it later. An item that
    cannot be written whole, for example because the disk is full, is taken
    off the file again.

    A crash can still leave a part of the last item. The next writer with
    ``append=True`` drops it before its first item and logs a warning. If the
    last line is something else that is not JSON, the writer raises
    :class:`~socialreaper.ConfigurationError` at once and leaves the file as it is.

    A file already at ``path`` is replaced at the first item, or when the
    writer closes without one. An exception that leaves a ``with`` block
    before the first item leaves the file as it was. A path that cannot be
    written is an error at once.
    """

    def __init__(self, path: StrPath, *, append: bool = False, encoding: str = "utf-8") -> None:
        self.path = Path(path)
        self.count = 0
        self._encoding = encoding
        self._file: LateFile | None = LateFile(
            self.path, append=append, encoding=encoding, newline="\n"
        )
        self._continues = append and not is_special(self.path)
        if self._continues:
            self._cut_off()

    def write(self, item: Any) -> None:
        """Write one item.

        Text that the file's encoding cannot hold, such as half of an emoji
        that an API cut off, is written as JSON escapes for that item.
        """
        if self._file is None:
            raise ValueError("the writer is closed")
        text = _json_text(item, None, self._encoding) + "\n"
        if self._continues:
            self._drop_cut_off()
            self._continues = False
        self._file.write(text)
        self.count += 1

    def _cut_off(self) -> int:
        """How many bytes at the end of the file are the start of a line that was not finished.

        A last line that is whole and only lacks its newline is not one.

        :raises ConfigurationError: If the last line is neither.
        """
        encoding, last, before = last_lines(self.path, self._encoding)
        decoder = codecs.getincrementaldecoder(encoding)()
        with contextlib.suppress(UnicodeError):
            text = decoder.decode(last)
            # The bytes of a character that is there in part.
            part = decoder.getstate()[0]
            if not part and not text.strip():
                return 0
            if _is_json(text) and "\n".encode(encoding).startswith(part):
                return len(part)
            # With no line before it, a list can be a whole file of items in JSON.
            fits = text[:1] != "[" if before is None else _is_json(before.decode(encoding))
            if fits and _starts_json(text):
                return len(last)
        raise ConfigurationError(
            f"{self.path} ends in a line that is not JSON, so no items can be added to it; "
            "correct or delete that line, or write to another file"
        )

    def _drop_cut_off(self) -> None:
        size = self._cut_off()
        if size:
            os.truncate(self.path, self.path.stat().st_size - size)
            log.warning(
                "%s ended in the middle of a line, as after a crash; dropped its last %s",
                self.path,
                "byte" if size == 1 else f"{size:,} bytes",
            )

    def close(self) -> None:
        """Close the file. If no item was written, this empties it, unless ``append`` was given."""
        file, self._file = self._file, None
        if file is not None:
            file.close()

    def _leave(self) -> bool:
        """Close after a failure before the first item, and say whether the file is as it was."""
        file, self._file = self._file, None
        return file is not None and file.leave()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None and not self.count:
            self._leave()
        else:
            self.close()


class CsvWriter:
    """Writes items to a CSV file, one row per item.

    The columns of a CSV file must be known before its first row, but items
    from an API do not all have the same keys. So unless ``fields`` names the
    columns, rows are kept in a temporary file as they arrive and the CSV is
    written by :meth:`close`, once every key has been seen. The temporary
    file keeps memory use flat however many items there are.

    An exception that leaves a ``with`` block after some items writes those
    items. One that leaves it before the first item leaves a file already at
    ``path`` as it was. A path that cannot be written is an error at once.

    If the CSV cannot be written at the end, for example because the disk is
    full, a file already at ``path`` stays as it was. The rows go to a JSON
    Lines file in the temporary directory, which only its owner can read, and
    the error names it. They are there as the CSV would have had them:
    flattened or cut down to ``fields``, and a list as text.

    Text that ``encoding`` cannot hold, such as half of an emoji that an API
    cut off, is written as a backslash escape like ``\\ud83d``.

    A list goes into one cell as JSON, whatever it holds, so the columns do
    not depend on how long the lists of the items are. A dictionary becomes a
    column for each of its values, or one cell of JSON with ``fields`` or
    without ``flat``.

    A :meth:`~socialreaper.Query.resumable` query saves its checkpoint as
    the loop goes, while the rows are still in the temporary file. If the
    process is then killed, the checkpoint file says those items are done and
    the CSV does not have them. Pass the query's iterator as ``iterator``
    and its checkpoint is saved only once the CSV is written::

        query = query.resumable("posts.checkpoint")
        iterator = iter(query)
        with CsvWriter("posts.csv", append=query.continuing, iterator=iterator) as out:
            for post in iterator:
                out.write(post)

    The first run then replaces a file already at ``path``, and later runs add
    to it. :func:`write_csv` does all this by itself.

    :param path: The file to write.
    :param fields: The columns, in order, each a key of the item or a path
        into it as :func:`get` takes it, with ``separator`` between keys:
        ``["id", "snippet.title", "snippet.tags"]``. A number in a path is a
        position in a list, such as ``"snippet.tags.0"``. Other keys are left
        out. A path that no item written had is logged as a warning when the
        writer closes.
    :param append: Add to an existing file instead of replacing it. If the new
        rows bring new columns, the file is rewritten with the old rows padded.
        The file is read once to check that it is in ``encoding``, and one that
        is not raises :class:`~socialreaper.ConfigurationError` at once.
    :param flat: Without ``fields``, flatten the dictionaries in each item, as
        :func:`flatten` does with ``lists=False``.
    :param separator: The separator :func:`flatten` uses, and that ``fields``
        has between keys.
    :param headers: Write the header row. A file without one has no column
        names to read, so appending to it needs ``fields``, in the order the
        file was written with.
    :param encoding: Text encoding of the file.
    :param iterator: The iterator of a resumable query whose items are
        written here, synchronous or asynchronous. Its checkpoint is saved
        when the CSV has been written, and not before.
    """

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
        self.path = Path(path)
        self.count = 0
        self._fixed = list(fields) if fields is not None else None
        self._found: set[str] = set()
        self._seen: dict[str, None] = {}
        self._append = append
        self._flat = flat
        self._separator = separator
        self._headers = headers
        self._encoding = encoding
        self._special = self._open_special()
        if append and self._has_rows():
            self._check_encoding()
            if not headers:
                self._check_headerless()
        self._held = _hold(iterator)
        # Without a buffer, a row is in the file or its write has failed.
        self._spool: IO[bytes] | None = tempfile.TemporaryFile(buffering=0)  # noqa: SIM115

    def write(self, item: Mapping[str, Any]) -> None:
        """Add one row."""
        if self._spool is None:
            raise ValueError("the writer is closed")
        if self._fixed is not None:
            row: dict[str, Any] = {}
            for field in self._fixed:
                value = get(item, field, _MISSING, separator=self._separator)
                if value is not _MISSING:
                    row[field] = value
                    self._found.add(field)
        elif self._flat:
            row = flatten(item, separator=self._separator, lists=False)
        else:
            row = dict(item)
        row = {key: _cell(value) for key, value in row.items()}
        self._hold_row(self._spool, _json_line(row))
        self._seen.update(dict.fromkeys(row))
        self.count += 1

    def _hold_row(self, spool: IO[bytes], line: bytes) -> None:
        """Add a row to the temporary file, or leave that with the rows before it.

        :raises OSError: If there is no room for it, about the temporary directory.
        """
        before = spool.tell()
        try:
            rest = memoryview(line)
            while rest:
                rest = rest[spool.write(rest) :]
        except OSError as exc:
            spool.seek(before)
            spool.truncate()
            raise OSError(
                exc.errno,
                f"{exc.strerror} (the rows for {self.path} wait there until it is written; "
                "TMPDIR can name another directory)",
                tempfile.gettempdir(),
            ) from exc

    def close(self) -> None:
        """Write the CSV file, then save the checkpoint of the ``iterator``.

        :raises OSError: If the file cannot be written. The error says where
            the rows are instead, and the checkpoint is not saved.
        """
        spool, self._spool = self._spool, None
        if spool is None:
            return
        with contextlib.closing(spool), _rescuing(self.path, "rows", _held_lines(spool)):
            self._finish(spool)
        if self.count:
            for field in dict.fromkeys(self._fixed or ()):
                if field not in self._found:
                    log.warning(
                        "%s: no item written had anything at %s; check the path", self.path, field
                    )
        if self._held is not None:
            self._held._save_last()

    def _leave(self) -> bool:
        """Close after a failure before the first item, and say whether the file is as it was."""
        spool, self._spool = self._spool, None
        if spool is not None:
            spool.close()
            if self._special is not None:
                self._special.close()
            if self._held is not None:
                self._held._save_last()
        return self._special is None

    def _open_special(self) -> IO[str] | None:
        """Open a pipe or a device now, as it has nothing to keep, and check that a file can be written."""
        check_writable(self.path)
        if is_special(self.path):
            return self.path.open(
                "w", encoding=self._encoding, errors="backslashreplace", newline=""
            )
        return None

    def _has_rows(self) -> bool:
        return self.path.is_file() and self.path.stat().st_size > 0

    def _check_encoding(self) -> None:
        """Refuse to append to a file that is in another encoding, wherever that shows."""
        with self.path.open("rb") as file:
            pieces = iter(lambda: file.read(2**20), b"")
            try:
                for _ in codecs.iterdecode(pieces, self._encoding):
                    pass
            except UnicodeError as exc:
                name = self._encoding.upper()
                raise ConfigurationError(
                    f"{self.path} is not in {name}, so no rows can be added to it; convert it to "
                    f"{name}, or give the encoding that it is in as encoding="
                ) from exc

    def _check_headerless(self) -> None:
        """Refuse to append to a file without a header row unless ``fields`` match it."""
        if self._fixed is None:
            raise ConfigurationError(
                f"{self.path} has no header row, so appending to it needs fields "
                "to give the order of its columns"
            )
        first = self._first_row() or []
        if len(first) != len(self._fixed):
            raise ConfigurationError(
                f"{self.path} has {len(first)} columns but fields names {len(self._fixed)}"
            )

    def _existing_fields(self) -> list[str] | None:
        if not (self._append and self._has_rows()):
            return None
        if not self._headers:
            # The first row holds values, not names, and __init__ has checked
            # that the columns given match the file.
            return self._fixed
        return self._first_row()

    def _first_row(self) -> list[str] | None:
        with self.path.open("r", encoding=self._encoding, newline="") as file, _long_cells():
            return next(csv.reader(file), None)

    def _finish(self, spool: IO[bytes]) -> None:
        new_fields = self._fixed if self._fixed is not None else list(self._seen)
        old_fields = self._existing_fields()
        rows = map(json.loads, _held_lines(spool))

        if old_fields is not None and set(new_fields) <= set(old_fields):
            encoding, starts_a_line = end_of(self.path, self._encoding)
            size = self.path.stat().st_size
            try:
                with self.path.open(
                    "a", encoding=encoding, errors="backslashreplace", newline=""
                ) as file:
                    if self.count and not starts_a_line:
                        file.write("\n")
                    self._writer(file, old_fields).writerows(rows)
            except BaseException:
                # The next run adds all of the rows again.
                os.truncate(self.path, size)
                raise
            return

        fields = list(dict.fromkeys([*(old_fields or []), *new_fields]))
        with (
            contextlib.closing(self._special)
            if self._special is not None
            else replacing(
                self.path, encoding=self._encoding, errors="backslashreplace", newline=""
            )
        ) as file:
            writer = self._writer(file, fields)
            if self._headers:
                writer.writeheader()
            if old_fields is not None:
                with (
                    self.path.open("r", encoding=self._encoding, newline="") as old,
                    _long_cells(),
                ):
                    writer.writerows(csv.DictReader(old))
            writer.writerows(rows)

    @staticmethod
    def _writer(file: IO[str], fields: Sequence[str]) -> csv.DictWriter[str]:
        return csv.DictWriter(
            file, fieldnames=fields, restval="", extrasaction="ignore", lineterminator="\n"
        )

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if exc_type is not None and not self.count:
            self._leave()
        else:
            self.close()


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
    :meth:`~socialreaper.Query.resumable` query that is continuing an earlier
    run adds to the file, and its checkpoint is saved once the file is written.
    See :class:`CsvWriter` for the parameters.
    """
    append = append or _continuing(items)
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
    query that is continuing an earlier run adds to the file.
    """
    append = append or _continuing(items)
    iterator = iter(items)
    try:
        with JsonlWriter(path, append=append) as writer:
            for item in iterator:
                writer.write(item)
    finally:
        if isinstance(iterator, QueryIterator):
            iterator.close()
    return writer.count


def write_json(items: Iterable[Any], path: StrPath, *, indent: int | None = 2) -> int:
    """Write items to a file as one JSON array and return how many were written.

    The file is written when the items run out, or when collecting them fails,
    with what was collected. If that is nothing, a file already at ``path``
    stays as it was. The items go to a temporary file first, which then takes
    its place, so the file is never left half written. A
    :meth:`~socialreaper.Query.resumable` query that is continuing an earlier
    run adds to the array already in the file, and its checkpoint is saved
    once the file is written.

    If the file cannot be written, for example because the disk is full, the
    items of this run go to a JSON Lines file in the temporary directory,
    which only its owner can read. The error names it, and the checkpoint is
    not saved.
    """
    target = Path(path)
    check_writable(target)
    earlier: list[Any] = []
    if _continuing(items) and target.is_file():
        earlier = json.loads(target.read_text(encoding="utf-8"))
    iterator = iter(items)
    held = _hold(iterator)
    data: list[Any] = []
    failed = True
    try:
        data.extend(iterator)
        failed = False
    finally:
        if data or not failed:
            with _rescuing(target, "items", map(_json_line, data)):
                text = _json_array(earlier + data, indent) + "\n"
                with replacing(target, encoding="utf-8") as file:
                    file.write(text)
        if held is not None:
            held._save_last()
    return len(data)


def _cell(value: Any) -> Any:
    """``value`` as a CSV cell holds it: lists and dictionaries as JSON."""
    if isinstance(value, (Mapping, list, tuple)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return value


@contextlib.contextmanager
def _long_cells() -> Generator[None, None, None]:
    """Let :mod:`csv` read cells longer than 128 KiB, as a long list in one cell can be."""
    limit = csv.field_size_limit(2**31 - 1)
    try:
        yield
    finally:
        csv.field_size_limit(limit)


def _json_line(item: Any) -> bytes:
    """``item`` as a line of a temporary file."""
    try:
        return (json.dumps(item, ensure_ascii=False, default=str) + "\n").encode()
    except UnicodeEncodeError:
        # UTF-8 cannot hold some of the text, such as half of a surrogate
        # pair. JSON escapes keep it exactly as the API sent it.
        return (json.dumps(item, default=str) + "\n").encode()


def _held_lines(file: IO[bytes]) -> Iterator[bytes]:
    """The lines of a temporary file from its start, leaving it open."""
    with open(file.fileno(), "rb", closefd=False) as lines:
        lines.seek(0)
        yield from lines


@contextlib.contextmanager
def _rescuing(path: Path, what: str, lines: Iterable[bytes]) -> Generator[None, None, None]:
    """Keep what was collected if the block fails to write it to ``path``, and say where.

    A block that is interrupted has not failed, nor has one that writes to a
    pipe whose reader has read enough.

    :param what: What was collected, such as rows, for the error.
    :param lines: The same as lines of JSON, which are read only if they are needed.
    :raises OSError: As the block does, with where the lines are. An error of
        another type gets a note about it.
    """
    try:
        yield
    except BrokenPipeError:
        raise
    except Exception as exc:
        words = _rescue(what, lines)
        if words and isinstance(exc, OSError) and exc.strerror:
            raise OSError(exc.errno, f"{exc.strerror} ({words})", str(path)) from exc
        if words:
            exc.add_note(f"{path} was not written, and {words}")
        raise


def _rescue(what: str, lines: Iterable[bytes]) -> str:
    """Write ``lines`` to a file in the temporary directory, and say what became of them."""
    lines = iter(lines)
    directory = "the temporary directory"
    try:
        first = next(lines, None)
        if first is None:
            return ""
        directory = tempfile.gettempdir()
        descriptor, name = tempfile.mkstemp(prefix="socialreaper-", suffix=".jsonl")
        try:
            with os.fdopen(descriptor, "wb") as file:
                file.write(first)
                file.writelines(lines)
        except BaseException:
            os.unlink(name)
            raise
    except Exception as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else exc
        return f"the {what} collected are lost, as {directory} cannot hold them either: {reason}"
    return f"the {what} collected are in {name}"


def _json_text(item: Any, indent: int | None, encoding: str = "utf-8") -> str:
    """JSON for one item, with escapes for any text that ``encoding`` cannot hold."""
    text = json.dumps(item, indent=indent, ensure_ascii=False)
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        return json.dumps(item, indent=indent)
    return text


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return False
    return True


def _starts_json(text: str) -> bool:
    """Whether ``text`` is the start of a line of JSON, so that something after it makes it whole."""
    ends, brackets = _OTHER_ENDS, ""
    for match in _STRING_OR_BRACKET.finditer(text):
        if match[0] in "[{":
            brackets = ("]" if match[0] == "[" else "}") + brackets
        elif match[0] in "]}":
            brackets = brackets[1:]
        elif not match[1]:
            ends = _STRING_ENDS
    return not text[:1].isspace() and any(_is_json(text + end + brackets) for end in ends)


def _json_array(items: Sequence[Any], indent: int | None) -> str:
    """The items as one JSON array, laid out as ``json.dumps`` would."""
    if not items:
        return "[]"
    texts = [_json_text(item, indent) for item in items]
    if indent is None:
        return "[" + ", ".join(texts) + "]"
    inside = " " * indent
    lines = [inside + text.replace("\n", "\n" + inside) for text in texts]
    return "[\n" + ",\n".join(lines) + "\n]"


def _hold(
    iterator: Iterator[Any] | QueryIterator[Any] | AsyncQueryIterator[Any] | None,
) -> QueryIterator[Any] | AsyncQueryIterator[Any] | None:
    """A resumable query's iterator, set to save its checkpoint only when told to."""
    if isinstance(iterator, (QueryIterator, AsyncQueryIterator)) and iterator._file is not None:
        iterator._autosave = False
        return iterator
    return None


def download(url: str, path: StrPath, *, timeout: float = 60.0) -> Path | None:
    """Download a file, such as an image or video an item links to.

    The file is written to a temporary file beside ``path``, which takes its
    place once the whole file has arrived. A download that fails part way
    leaves no partial file, and a file already at ``path`` stays as it was.

    No client sends the request, so there are no retries, rate limits or
    client proxy settings. httpx still reads proxy environment variables
    such as ``HTTPS_PROXY``.

    :param url: The address of the file.
    :param path: Where to save it. Missing directories are created.
    :param timeout: Seconds to wait for the server.
    :return: The path written, or ``None`` if the server did not answer 200.
    :raises NetworkError: If the file did not arrive whole.
    """
    target = Path(path)
    if problem := url_problem(url):
        raise NetworkError(f"the URL {problem}", request=Request.from_url(url))
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=timeout) as response:
            if response.status_code != 200:
                return None
            with replacing(target, "wb") as file:
                for chunk in response.iter_bytes():
                    file.write(chunk)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise NetworkError(f"{type(exc).__name__}: {exc}", request=Request.from_url(url)) from exc
    return target


def _continuing(items: Iterable[Any]) -> bool:
    return isinstance(items, Query) and items.continuing
