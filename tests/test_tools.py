"""Output helpers."""

from __future__ import annotations

import asyncio
import csv
import http.server
import json
import threading
from pathlib import Path

import pytest

from socialreaper import NotFoundError, Retry
from socialreaper.tools import (
    CsvWriter,
    JsonlWriter,
    download,
    flatten,
    write_csv,
    write_json,
    write_jsonl,
)

from .toy import ToyServer, toy


def rows(path):
    with path.open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def header(path):
    return path.read_text(encoding="utf-8").splitlines()[0].split(",")


# -- flatten -----------------------------------------------------------------


def test_flatten_nested_dictionaries_and_lists():
    # 1.x used collections.MutableMapping, which Python 3.10 removed.
    nested = {"id": 1, "user": {"name": "ada", "tags": ["a", {"deep": True}]}, "empty": {}}
    assert flatten(nested) == {
        "id": 1,
        "user.name": "ada",
        "user.tags.0": "a",
        "user.tags.1.deep": True,
    }


def test_flatten_uses_the_separator_at_every_level():
    # 1.x dropped a custom separator inside lists.
    assert flatten({"a": {"b": [{"c": 1}]}}, separator="/") == {"a/b/0/c": 1}


def test_flatten_with_a_parent_key():
    assert flatten({"a": 1}, "root") == {"root.a": 1}
    assert flatten({"a": 1}, False) == {"a": 1}


def test_flatten_leaves_the_input_alone():
    nested = {"a": {"b": 1}}
    flatten(nested)
    assert nested == {"a": {"b": 1}}


# -- write_csv ---------------------------------------------------------------


def test_write_csv_flattens_and_unions_columns(tmp_path):
    path = tmp_path / "out" / "data.csv"
    count = write_csv([{"id": 1, "user": {"name": "ada"}}, {"id": 2, "likes": 5}], path)
    assert count == 2
    assert header(path) == ["id", "user.name", "likes"]
    assert rows(path) == [
        {"id": "1", "user.name": "ada", "likes": ""},
        {"id": "2", "user.name": "", "likes": "5"},
    ]


def test_write_csv_takes_a_query(tmp_path):
    client, _, _ = toy()
    path = tmp_path / "posts.csv"
    assert write_csv(client.posts(limit=3), path) == 3
    assert [row["id"] for row in rows(path)] == ["p0", "p1", "p2"]


def test_write_csv_with_fixed_fields(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": 1, "b": 2, "c": 3}, {"a": 4}], path, fields=["c", "a"])
    assert path.read_text() == "c,a\n3,1\n,4\n"


def test_write_csv_without_flattening_or_headers(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": {"b": 1}}], path, flat=False, headers=False)
    assert path.read_text() == "{'b': 1}\n"


def test_write_csv_handles_commas_quotes_newlines_and_unicode(tmp_path):
    path = tmp_path / "data.csv"
    text = 'She said "hi",\nthen left 👋'
    write_csv([{"text": text}], path)
    assert rows(path) == [{"text": text}]


def test_write_csv_replaces_an_existing_file_by_default(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": 1}], path)
    write_csv([{"b": 2}], path)
    assert rows(path) == [{"b": "2"}]


def test_append_with_the_same_columns_adds_rows(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": 1, "b": 2}], path)
    write_csv([{"b": 4, "a": 3}], path, append=True)
    assert path.read_text() == "a,b\n1,2\n3,4\n"


def test_append_with_new_columns_rewrites_the_file(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": 1, "b": 2}], path)
    write_csv([{"a": 3, "c": 9}], path, append=True)
    assert header(path) == ["a", "b", "c"]
    assert rows(path) == [{"a": "1", "b": "2", "c": ""}, {"a": "3", "b": "", "c": "9"}]


def test_append_to_a_missing_file_creates_it(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": 1}], path, append=True)
    assert path.read_text() == "a\n1\n"


def test_csv_writer_takes_items_one_at_a_time(tmp_path):
    path = tmp_path / "data.csv"
    with CsvWriter(path) as writer:
        writer.write({"a": 1})
        assert not path.exists()  # written on close, once all columns are known
        writer.write({"b": 2})
    assert writer.count == 2
    assert header(path) == ["a", "b"]
    with pytest.raises(ValueError, match="closed"):
        writer.write({"a": 1})


def test_an_empty_csv_has_no_rows(tmp_path):
    path = tmp_path / "data.csv"
    assert write_csv([], path) == 0
    assert rows(path) == []


# -- JSON ---------------------------------------------------------------------


def test_write_jsonl_and_append(tmp_path):
    path = tmp_path / "data.jsonl"
    assert write_jsonl([{"a": 1}, {"b": "é"}], path) == 2
    assert write_jsonl([{"c": 3}], path, append=True) == 1
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [{"a": 1}, {"b": "é"}, {"c": 3}]
    assert "é" in lines[1]


def test_jsonl_writer_flushes_each_item(tmp_path):
    path = tmp_path / "data.jsonl"
    with JsonlWriter(path) as writer:
        writer.write({"a": 1})
        assert path.read_text() == '{"a": 1}\n'
    with pytest.raises(ValueError, match="closed"):
        writer.write({})


def test_write_json(tmp_path):
    path = tmp_path / "data.json"
    assert write_json(iter([{"a": 1}, {"b": 2}]), path) == 2
    assert json.loads(path.read_text()) == [{"a": 1}, {"b": 2}]


# -- download ------------------------------------------------------------------


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/image.png":
            body = b"\x89PNG fake image bytes"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/image.png")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def file_server():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_download_into_a_new_folder(tmp_path, file_server):
    saved = download(f"{file_server}/image.png", tmp_path / "new" / "folder" / "a.png")
    assert saved == tmp_path / "new" / "folder" / "a.png"
    assert saved.read_bytes() == b"\x89PNG fake image bytes"


def test_download_follows_redirects_and_skips_missing_files(tmp_path, file_server):
    assert download(f"{file_server}/moved", tmp_path / "b.png").exists()
    assert download(f"{file_server}/missing", tmp_path / "c.png") is None
    assert not (tmp_path / "c.png").exists()


# -- resumable queries -----------------------------------------------------

EVERYTHING = ["p0c0", "p0c1", "p1c0", "p1c1", "p2c0", "p2c1"]


def _interrupted(tmp_path, write, name):
    client, server, _ = toy(ToyServer(posts=3, comments=2), retry=Retry(attempts=0))
    server.broken.add("p1")
    progress = tmp_path / "progress.json"
    with pytest.raises(NotFoundError):
        write(client.posts().comments().resumable(progress), tmp_path / name)
    server.broken.clear()
    return write(client.posts().comments().resumable(progress), tmp_path / name)


def test_writers_add_to_their_file_when_a_query_continues(tmp_path):
    assert _interrupted(tmp_path, write_jsonl, "items.jsonl") == 4
    with (tmp_path / "items.jsonl").open() as file:
        assert [json.loads(line)["id"] for line in file] == EVERYTHING


def test_csv_progress_is_saved_once_the_rows_are_written(tmp_path):
    assert _interrupted(tmp_path, write_csv, "items.csv") == 4
    assert [row["id"] for row in rows(tmp_path / "items.csv")] == EVERYTHING


def test_a_json_array_is_extended_when_a_query_continues(tmp_path):
    assert _interrupted(tmp_path, write_json, "items.json") == 4
    assert [item["id"] for item in json.loads((tmp_path / "items.json").read_text())] == EVERYTHING


@pytest.mark.parametrize("asynchronous", [False, True])
def test_a_csv_writer_holds_the_progress_of_the_iterator_it_is_given(tmp_path, asynchronous):
    progress = tmp_path / "posts.progress"
    path = tmp_path / "posts.csv"
    client, _, _ = toy(ToyServer(posts=10, page_size=5))

    async def collect(killed_after: int | None = None) -> None:
        query = client.posts().resumable(progress, every=0)
        iterator = aiter(query) if asynchronous else iter(query)
        out = CsvWriter(path, append=True, progress=iterator)
        for count in range(1, 100):
            try:
                post = await anext(iterator) if asynchronous else next(iterator)
            except (StopIteration, StopAsyncIteration):
                break
            out.write(post)
            if count == killed_after:
                # Stopped outright, by kill -9 or a power cut: the CSV is never
                # written, and only the operating system closes the temporary file.
                assert out._spool is not None
                out._spool.close()
                return
        out.close()

    asyncio.run(collect(killed_after=6))
    assert not path.exists()
    asyncio.run(collect())
    assert [row["id"] for row in rows(path)] == [f"p{n}" for n in range(10)]


def test_a_csv_writer_saves_the_progress_it_holds_when_the_loop_fails(tmp_path):
    client, server, _ = toy(ToyServer(posts=3, comments=2), retry=Retry(attempts=0))
    server.broken.add("p1")
    progress = tmp_path / "progress.json"
    path = tmp_path / "items.csv"

    def copy() -> None:
        iterator = iter(client.posts().comments().resumable(progress))
        with CsvWriter(path, append=True, progress=iterator) as out:
            for item in iterator:
                out.write(item)

    with pytest.raises(NotFoundError):
        copy()
    assert json.loads(progress.read_text())["items"] == 2
    server.broken.clear()
    copy()
    assert [row["id"] for row in rows(path)] == EVERYTHING
    # An iterator without a progress file has nothing to hold.
    with CsvWriter(tmp_path / "plain.csv", progress=iter(client.posts())) as out:
        out.write({"id": "x"})
    assert [row["id"] for row in rows(tmp_path / "plain.csv")] == ["x"]


# -- text that a file cannot hold ------------------------------------------------

# Half of an emoji, as an API sends it when it cuts text off in the middle of one.
CUT = "cut off \ud83d"
ITEMS = [{"id": "p0", "text": "fine é"}, {"id": "p1", "text": CUT}, {"id": "p2", "text": "fine"}]


def test_jsonl_escapes_what_the_file_cannot_hold(tmp_path):
    path = tmp_path / "items.jsonl"
    assert write_jsonl(ITEMS, path) == 3
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == ITEMS
    assert "\\ud83d" in lines[1]
    assert "é" in lines[0]


def test_json_escapes_what_the_file_cannot_hold(tmp_path):
    path = tmp_path / "items.json"
    assert write_json(ITEMS, path) == 3
    assert json.loads(path.read_text(encoding="utf-8")) == ITEMS
    assert write_json(ITEMS, path, indent=None) == 3
    assert json.loads(path.read_text(encoding="utf-8")) == ITEMS


def test_write_json_lays_items_out_as_json_does(tmp_path):
    path = tmp_path / "items.json"
    items = [{"a": [1, {"b": "é"}]}, [], "x"]
    for indent in (None, 0, 2, 4):
        write_json(items, path, indent=indent)
        expected = json.dumps(items, indent=indent, ensure_ascii=False) + "\n"
        assert path.read_text(encoding="utf-8") == expected, indent
    write_json([], path)
    assert path.read_text() == "[]\n"


def test_csv_writes_what_the_file_cannot_hold_as_an_escape(tmp_path):
    path = tmp_path / "items.csv"
    assert write_csv(ITEMS, path) == 3
    assert [row["text"] for row in rows(path)] == ["fine é", "cut off \\ud83d", "fine"]
    write_csv([{"id": "p3", "text": CUT, "more": 1}], path, append=True)
    assert [row["text"] for row in rows(path)][-1] == "cut off \\ud83d"


@pytest.mark.parametrize(
    ("write", "name"),
    [(write_jsonl, "items.jsonl"), (write_csv, "items.csv"), (write_json, "x.json")],
)
def test_a_resumable_query_gets_past_text_the_file_cannot_hold(tmp_path, write, name):
    client, server, _ = toy(ToyServer(posts=3, comments=1))
    server.posts[1]["title"] = CUT
    progress = tmp_path / "progress.json"
    assert write(client.posts().resumable(progress, every=0), tmp_path / name) == 3
    assert json.loads(progress.read_text())["checkpoint"] == {"done": True}


def test_write_json_keeps_the_earlier_file_when_writing_fails(tmp_path):
    path = tmp_path / "items.json"
    write_json([{"a": 1}], path)
    with pytest.raises(TypeError):
        write_json([{"a": 2}, {"b": object()}], path)
    assert json.loads(path.read_text()) == [{"a": 1}]
    assert [file.name for file in tmp_path.iterdir()] == ["items.json"]


def test_progress_is_not_saved_when_the_csv_cannot_be_written(tmp_path, monkeypatch):
    progress = tmp_path / "progress.json"
    client, _, _ = toy()

    def disk_full(self, spool):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(CsvWriter, "_finish", disk_full)
        with pytest.raises(OSError, match="No space"):
            write_csv(client.posts().resumable(progress), tmp_path / "posts.csv")
    assert not progress.exists()
    assert write_csv(client.posts().resumable(progress), tmp_path / "posts.csv") == 5


def test_progress_is_not_saved_when_the_json_cannot_be_written(tmp_path, monkeypatch):
    progress = tmp_path / "progress.json"
    client, _, _ = toy()
    real_replace = Path.replace

    def disk_full(self, target):
        if Path(target).name == "posts.json":
            raise OSError(28, "No space left on device")
        return real_replace(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", disk_full)
        with pytest.raises(OSError, match="No space"):
            write_json(client.posts().resumable(progress), tmp_path / "posts.json")
    assert list(tmp_path.iterdir()) == []
    assert write_json(client.posts().resumable(progress), tmp_path / "posts.json") == 5


def test_a_write_that_fails_part_way_saves_the_items_before_it(tmp_path, monkeypatch):
    progress = tmp_path / "progress.json"
    path = tmp_path / "posts.jsonl"
    client, _, _ = toy()
    real_write = JsonlWriter.write

    def breaks(self, item):
        if item["id"] == "p3":
            raise OSError(28, "No space left on device")
        real_write(self, item)

    with monkeypatch.context() as patch:
        patch.setattr(JsonlWriter, "write", breaks)
        with pytest.raises(OSError, match="No space"):
            write_jsonl(client.posts().resumable(progress, every=3600), path)
    assert json.loads(progress.read_text())["items"] == 3
    assert write_jsonl(client.posts().resumable(progress), path) == 2
    assert [json.loads(line)["id"] for line in path.read_text().splitlines()] == [
        "p0",
        "p1",
        "p2",
        "p3",
        "p4",
    ]
