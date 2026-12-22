"""How the files that the package writes take the place of earlier ones."""

from __future__ import annotations

import errno
import os
import stat
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from socialreaper import cli
from socialreaper.files import replacing
from socialreaper.query import _CheckpointFile, _LeftOut
from socialreaper.testing import Cassette
from socialreaper.tools import write_csv, write_json, write_jsonl

posix = pytest.mark.skipif(os.name != "posix", reason="needs POSIX permissions")

NOWHERE = cli._Reached(None, _LeftOut())
#: Everything that writes a file and replaces the one that was there. A download is in
#: test_tools.py, with the server that it needs.
WRITERS: dict[str, Callable[[Path], object]] = {
    "csv": lambda path: write_csv([{"id": 1}], path),
    "json": lambda path: write_json([{"id": 1}], path),
    "jsonl": lambda path: write_jsonl([{"id": 1}], path),
    "cassette": lambda path: Cassette(path).save(),
    "checkpoint file": lambda path: _CheckpointFile(path, 0).save(None, 1),
    "checkpoint": lambda path: cli._save_checkpoint(path, {}, NOWHERE, 1),
}
every_writer = pytest.mark.parametrize("write", list(WRITERS.values()), ids=list(WRITERS))


@pytest.fixture(autouse=True)
def _umask():
    before = os.umask(0o027)
    yield
    os.umask(before)


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@posix
@every_writer
def test_a_new_file_follows_the_umask(tmp_path, write):
    write(tmp_path / "new" / "file")
    assert mode(tmp_path / "new" / "file") == 0o640


@posix
@every_writer
@pytest.mark.parametrize("before", [0o600, 0o664])
def test_a_file_keeps_its_permissions(tmp_path, write, before):
    path = tmp_path / "file"
    path.write_text("old")
    path.chmod(before)
    write(path)
    assert path.read_text() != "old"
    assert mode(path) == before
    assert list(tmp_path.iterdir()) == [path]


@posix
def test_a_csv_that_gains_a_column_keeps_its_permissions(tmp_path):
    path = tmp_path / "file.csv"
    write_csv([{"id": 1}], path)
    path.chmod(0o664)
    write_csv([{"id": 2, "text": "b"}], path, append=True)
    assert path.read_text() == "id,text\n1,\n2,b\n"
    assert mode(path) == 0o664


@every_writer
def test_a_link_stays_and_its_file_is_written(tmp_path, write):
    link = tmp_path / "link"
    link.symlink_to(Path("data") / "file")
    file = tmp_path / "data" / "file"
    # The link can point to a file that is not there yet, nor its directory.
    write(link)
    first = file.read_text()
    file.write_text("old")
    write(link)
    assert link.is_symlink()
    assert not file.is_symlink()
    assert file.read_text() == first
    assert list(file.parent.iterdir()) == [file]


@posix
def test_nobody_else_can_read_the_new_file_before_the_old_one_is_replaced(tmp_path):
    path = tmp_path / "file"
    path.write_text("old")
    path.chmod(0o600)
    os.umask(0)
    with replacing(path) as file:
        file.write("new")
        [other] = set(tmp_path.iterdir()) - {path}
        assert mode(other) == 0o600
        assert path.read_text() == "old"
    assert path.read_text() == "new"


@posix
def test_another_group_does_not_get_what_the_old_one_could_do(tmp_path, monkeypatch):
    path = tmp_path / "file"
    path.write_text("old")
    path.chmod(0o664)
    real, asked = Path.stat, []

    def of_another_group(self, **options):
        result = list(real(self, **options))
        if self == path:
            result[stat.ST_GID] += 1
        return os.stat_result(result)

    def refuse(name, owner, group):
        asked.append((owner, group))
        raise PermissionError(errno.EPERM, "Operation not permitted")

    owner, group = path.stat().st_uid, path.stat().st_gid
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", of_another_group)
        patch.setattr(os, "chown", refuse)
        with replacing(path) as file:
            file.write("new")
    assert asked == [(owner, group + 1), (-1, group + 1)]
    assert mode(path) == 0o604


def test_a_failure_keeps_the_old_file_and_leaves_no_other(tmp_path):
    path = tmp_path / "file"

    def interrupted() -> None:
        with replacing(path) as file:
            file.write("half")
            raise KeyboardInterrupt

    for _ in range(2):
        with pytest.raises(KeyboardInterrupt):
            interrupted()
        assert [entry.read_text() for entry in tmp_path.iterdir()] == ["old"] * path.exists()
        path.write_text("old")


def test_two_runs_that_write_one_file_at_once_do_not_mix(tmp_path):
    path = tmp_path / "file"
    with replacing(path) as first, replacing(path) as second:
        first.write("first")
        first.flush()
        second.write("2nd")
    assert path.read_text() == "first"
    assert list(tmp_path.iterdir()) == [path]


@posix
def test_a_file_in_a_directory_that_takes_no_new_ones_is_written_over(tmp_path):
    folder = tmp_path / "folder"
    folder.mkdir()
    path = folder / "file.csv"
    write_csv([{"id": n, "text": "long enough"} for n in range(9)], path)
    folder.chmod(0o500)
    if os.access(folder, os.W_OK):
        pytest.skip("this user can write anywhere")
    try:
        write_csv([{"id": 9, "more": "x"}], path, append=True)
        assert path.read_text().splitlines()[-2:] == ["8,long enough,", "9,,x"]
        write_csv([{"id": 1}], path)
        assert path.read_text() == "id\n1\n"
        with pytest.raises(PermissionError, match=r"other\.csv"):
            write_csv([{"id": 1}], folder / "other.csv")
    finally:
        folder.chmod(0o700)
    assert list(folder.iterdir()) == [path]


@posix
def test_a_file_that_is_mounted_by_itself_is_written_over(tmp_path, monkeypatch):
    path = tmp_path / "file"
    path.write_text("old and longer")
    path.chmod(0o664)

    def busy(self, target):
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(Path, "replace", busy)
    before = path.stat().st_ino
    write_json([], path)
    assert (path.read_text(), path.stat().st_ino, mode(path)) == ("[]\n", before, 0o664)
    # A new file has nothing to write over.
    with pytest.raises(OSError, match="busy"):
        write_json([], tmp_path / "new")
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
@pytest.mark.parametrize("write", [WRITERS["csv"], WRITERS["json"], WRITERS["jsonl"]])
def test_a_named_pipe_is_written_to_and_not_replaced(tmp_path, write):
    path = tmp_path / "pipe"
    os.mkfifo(path)
    read: list[str] = []
    reader = threading.Thread(target=lambda: read.append(path.read_text()), daemon=True)
    reader.start()
    write(path)
    reader.join(timeout=10)
    assert "1" in read[0]
    assert path.is_fifo()
    assert list(tmp_path.iterdir()) == [path]
