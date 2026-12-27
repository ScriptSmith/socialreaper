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

__all__ = ["LateFile", "check_writable", "ends_line", "is_special", "replacing"]

#: Why a file that can be written may still not be replaced: its directory
#: takes no new files, or it is mounted by itself, as into a container.
_ONLY_IN_PLACE = {errno.EACCES, errno.EPERM, errno.EROFS, errno.EBUSY, errno.EXDEV}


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
            # Where no file can be made, tempfile tries another name for ever on some
            # versions of Python for Windows.
            descriptor, made = _create(directory, None)
        except OSError as exc:
            raise OSError(exc.errno, exc.strerror, str(path)) from exc
        os.close(descriptor)
        made.unlink()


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


class LateFile:
    """A text file that is opened, and so replaced, when it is first written to or closed.

    Until then a file already at the path stays as it was, and :meth:`leave`
    keeps it after a failure. That the path can be written is checked at
    once, without changing or creating a file there.

    With ``append``, text is added to the file, on a line of its own if the
    last one lacks its newline.
    """

    def __init__(
        self, path: Path, *, append: bool = False, encoding: str = "utf-8", newline: str = "\n"
    ) -> None:
        self.path = path
        self._append = append
        self._encoding = encoding
        self._newline = newline
        self._start = ""
        self._file: IO[bytes] | None = None
        self.special = is_special(path)
        check_writable(path)
        #: The size of the file in bytes, or ``None`` as long as it is still to be replaced.
        self.size: int | None = None
        if self.special:
            # A pipe or a device holds nothing to keep, and whatever reads a
            # pipe would take a file closed after a check for its end.
            self._open()
        elif append and path.exists():
            self.size = path.stat().st_size

    def _open(self) -> IO[bytes]:
        if self._file is None:
            Path(os.path.realpath(self.path)).parent.mkdir(parents=True, exist_ok=True)
            encoding, size = self._encoding, 0
            if self._append and not self.special and self.path.exists():
                size = self.path.stat().st_size
                if size:
                    # A byte order mark belongs at the start of a file only.
                    encoding = encoding.removesuffix("-sig")
                    self._start = "" if ends_line(self.path) else "\n"
            self._encoder = codecs.getincrementalencoder(encoding)()
            # Without a buffer, text is in the file or its write has failed. A
            # buffer would keep the rest of it and write that when it is closed.
            self._file = self.path.open("ab" if self._append else "wb", buffering=0)
            self.size = size
        return self._file

    def write(self, text: str) -> None:
        """Add ``text``, or leave the file with what was in it before."""
        file = self._open()
        state = self._encoder.getstate()
        # Others may add to the same file.
        size = 0 if self.special else file.seek(0, os.SEEK_END)
        try:
            data = self._encoder.encode((self._start + text).replace("\n", self._newline))
            rest = memoryview(data)
            while rest:
                rest = rest[file.write(rest) :]
            self.size = size + len(data)
        except BaseException:
            self._encoder.setstate(state)
            with contextlib.suppress(OSError):
                self.cut(size)
            raise
        self._start = ""

    def cut(self, size: int) -> None:
        """Take off what follows the first ``size`` bytes of the file."""
        if self._file is not None and not self.special:
            self._file.truncate(size)
            self._file.seek(size)
            self.size = size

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


def ends_line(path: Path) -> bool:
    with path.open("rb") as file:
        file.seek(-1, os.SEEK_END)
        return file.read() == b"\n"
