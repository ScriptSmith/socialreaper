"""Replacing files and adding to them, for everything in the package that writes one."""

from __future__ import annotations

import codecs
import contextlib
import errno
import os
import secrets
import shutil
import stat
import tempfile
from collections.abc import Generator
from pathlib import Path
from typing import IO, Any

__all__ = ["check_writable", "end_of", "is_special", "replacing"]

#: Why a file that can be written may still not be replaced: its directory
#: takes no new files, or it is mounted by itself, as into a container.
_ONLY_IN_PLACE = {errno.EACCES, errno.EPERM, errno.EROFS, errno.EBUSY, errno.EXDEV}

#: The encodings that start a file with a mark, and what each mark says the text after it is in.
_MARKS = {
    "utf-8-sig": {codecs.BOM_UTF8: "utf-8"},
    "utf-16": {codecs.BOM_UTF16_LE: "utf-16-le", codecs.BOM_UTF16_BE: "utf-16-be"},
    "utf-32": {codecs.BOM_UTF32_LE: "utf-32-le", codecs.BOM_UTF32_BE: "utf-32-be"},
}


def is_special(path: Path) -> bool:
    """Whether something other than a file is at ``path``, such as a pipe, a device or a directory."""
    try:
        return not stat.S_ISREG(path.stat().st_mode)
    except FileNotFoundError:
        return False


def check_writable(path: Path) -> None:
    """Raise the error that writing ``path`` would end in, without making or changing anything.

    :raises OSError: If ``path`` is a directory, or a file or a new file there
        cannot be written.
    """
    if path.is_dir():
        raise OSError(errno.EISDIR, os.strerror(errno.EISDIR), str(path))
    if is_special(path):
        if not os.access(path, os.W_OK):
            raise OSError(errno.EACCES, os.strerror(errno.EACCES), str(path))
    elif path.exists():
        path.open("ab").close()
    else:
        directory = Path(os.path.realpath(path)).parent
        while not directory.exists():
            directory = directory.parent
        try:
            with tempfile.TemporaryFile(dir=directory):
                pass
        except OSError as exc:
            raise OSError(exc.errno, exc.strerror, str(path)) from exc


@contextlib.contextmanager
def replacing(path: Path, mode: str = "w", **options: Any) -> Generator[IO[Any], None, None]:
    """A new file to write, which takes the place of ``path`` when the block ends.

    If the block raises, ``path`` stays as it was and the new file is deleted.
    Missing directories are created. The new file gets the permissions of the
    old one, and only its owner can read it until then. If there is no old one
    it has those that the umask gives. A symbolic link stays, and the file it
    points to is replaced. A pipe or a device is written to as it is.

    A file that can be written but not replaced, for example in a directory
    that takes no new files, is written over once the block has ended.

    :param mode: ``"w"`` or ``"wb"``.
    :param options: As for :func:`open`, such as ``encoding``.
    """
    if is_special(path):
        with path.open(mode, **options) as file:
            yield file
        return
    old = path.stat() if path.exists() else None
    target = Path(os.path.realpath(path))
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor, temporary = _create(target.parent, old)
    except OSError as exc:
        raise OSError(exc.errno, exc.strerror, str(path)) from exc
    try:
        with os.fdopen(descriptor, mode, **options) as file:
            yield file
        if old is None:
            temporary.replace(target)
        else:
            _copy_access(old, temporary)
            _replace(target, temporary)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _create(directory: Path, old: os.stat_result | None) -> tuple[int, Path]:
    """Create the new file under a name that no other run uses, and open it."""
    path = directory / f".socialreaper-{secrets.token_hex(4)}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        # The system takes the umask off this mode. Python could only read the
        # umask by changing it, for every thread.
        return os.open(path, flags, 0o666 if old is None else 0o600), path
    except OSError as exc:
        if old is None or exc.errno not in _ONLY_IN_PLACE:
            raise
    descriptor, name = tempfile.mkstemp()
    return descriptor, Path(name)


def _copy_access(old: os.stat_result, path: Path) -> None:
    """Give ``path`` the permissions of the old file, and its owner and group where allowed."""
    mode = stat.S_IMODE(old.st_mode)
    new = path.stat()
    if (new.st_uid, new.st_gid) != (old.st_uid, old.st_gid):
        try:
            os.chown(path, old.st_uid, old.st_gid)
        except PermissionError:
            try:
                os.chown(path, -1, old.st_gid)
            except PermissionError:
                # What the old group could do is not for another one.
                mode &= ~stat.S_IRWXG
    path.chmod(mode)


def _replace(target: Path, temporary: Path) -> None:
    try:
        temporary.replace(target)
    except OSError as exc:
        if exc.errno not in _ONLY_IN_PLACE:
            raise
        with temporary.open("rb") as new, target.open("r+b") as file:
            shutil.copyfileobj(new, file)
            file.truncate()
        temporary.unlink()


def end_of(path: Path, encoding: str) -> tuple[str, bool]:
    """The encoding for text added to ``path``, and whether that text starts a line.

    A byte order mark at the start of the file says what the rest of it is
    in, which need not be what ``encoding`` gives a new file. The text starts
    a line after a newline, after nothing but a mark, and in a new file.
    """
    marks = _MARKS.get(codecs.lookup(encoding).name, {})
    try:
        with path.open("rb") as file:
            start = file.read(4)
            mark = next((mark for mark in marks if start.startswith(mark)), b"")
            encoder = codecs.getincrementalencoder(marks.get(mark, encoding))()
            # What comes first in a file can have a byte order mark before it.
            encoder.encode("\n")
            newline = encoder.encode("\n")
            size = file.seek(0, os.SEEK_END)
            file.seek(-min(size, len(newline)), os.SEEK_END)
            return marks.get(mark, encoding), size == len(mark) or file.read() == newline
    except OSError:
        # There is no file, or one that can be added to and not read.
        return encoding, True
