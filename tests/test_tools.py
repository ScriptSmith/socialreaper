"""Output helpers."""

from __future__ import annotations

import asyncio
import csv
import errno
import gzip
import http.server
import json
import logging
import os
import stat
import subprocess
import sys
import textwrap
import threading
import tracemalloc
from collections.abc import Callable
from datetime import date
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import NoReturn

import pytest

from socialreaper import (
    ApiError,
    ConfigurationError,
    ForbiddenError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    ResponseError,
    Retry,
    ServerError,
    tools,
)
from socialreaper.query import DONE
from socialreaper.testing import json_response
from socialreaper.tools import (
    CsvWriter,
    JsonlWriter,
    download,
    flatten,
    get,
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


def test_flatten_can_leave_lists_whole():
    nested = {"id": 1, "user": {"tags": ["a", {"deep": {"er": 1}}], "none": []}}
    assert flatten(nested, lists=False) == {
        "id": 1,
        "user.tags": ["a", {"deep": {"er": 1}}],
        "user.none": [],
    }


def test_flatten_leaves_the_input_alone():
    nested = {"a": {"b": 1}}
    flatten(nested)
    assert nested == {"a": {"b": 1}}


# -- get -------------------------------------------------------------------

THREAD = {
    "id": "t1",
    "snippet": {
        "topLevelComment": {"snippet": {"textOriginal": "First!", "likeCount": 0}},
        "tags": ["a", "b"],
        "parent": None,
    },
    "sizes": {"75": "small.jpg", "a.b": "dotted"},
}


def test_get_follows_a_dotted_path():
    assert get(THREAD, "snippet.topLevelComment.snippet.textOriginal") == "First!"
    assert get(THREAD, "snippet.topLevelComment.snippet.likeCount") == 0
    assert get(THREAD, "snippet.tags") == ["a", "b"]
    assert get(THREAD, "snippet.tags.1") == "b"


@pytest.mark.parametrize(
    "path",
    [
        "missing",
        "snippet.missing.deeper",
        "snippet.tags.2",
        "snippet.tags.x",
        "snippet.tags.-1",
        "snippet.tags.\u00b2",
        "id.0",
        "snippet.parent.id",
    ],
)
def test_get_gives_the_default_when_there_is_nothing_at_the_path(path):
    assert get(THREAD, path) is None
    assert get(THREAD, path, "") == ""


def test_get_gives_a_null_that_is_there_and_not_the_default():
    assert get(THREAD, "snippet.parent", "default") is None
    assert get(None, "a", "default") == "default"


def test_get_reads_numbered_keys_and_takes_the_keys_as_a_tuple():
    # Some APIs key dictionaries by number, such as image sizes.
    assert get(THREAD, "sizes.75") == "small.jpg"
    assert get(THREAD, ("sizes", 75)) == "small.jpg"
    assert get(THREAD, ("sizes", "a.b")) == "dotted"
    assert get(THREAD, ("snippet", "tags", 0)) == "a"
    assert get(THREAD, ("snippet", "tags", True)) is None
    assert get(THREAD, ()) is THREAD
    assert get({"tags": [1]}, "tags." + "9" * 5000) is None


def test_get_takes_a_whole_path_that_is_one_key_first():
    flat = {"user.name": "ada", "user": {"name": "grace"}}
    assert get(flat, "user.name") == "ada"
    assert get(flat, ("user", "name")) == "grace"
    assert get({"a": {"b_c": 1}}, "a_b_c", separator="_") is None
    assert get({"a": {"b": 1}}, "a/b", separator="/") == 1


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


def test_a_list_goes_into_one_csv_cell(tmp_path):
    path = tmp_path / "data.csv"
    items = [
        {"id": 1, "kids": [1, 2, 3], "user": {"tags": ["é"]}},
        {"id": 2, "kids": [], "user": {"tags": [{"name": "a", "at": [0, 1]}]}},
        {"id": 3, "user": {"name": "ada"}},
    ]
    write_csv(items, path)
    assert header(path) == ["id", "kids", "user.tags", "user.name"]
    assert rows(path) == [
        {"id": "1", "kids": "[1, 2, 3]", "user.tags": '["é"]', "user.name": ""},
        {"id": "2", "kids": "[]", "user.tags": '[{"name": "a", "at": [0, 1]}]', "user.name": ""},
        {"id": "3", "kids": "", "user.tags": "", "user.name": "ada"},
    ]
    with CsvWriter(path, fields=["id", "kids.0", "user.tags.0.name"]) as writer:
        for item in items:
            writer.write(item)
    assert path.read_text() == "id,kids.0,user.tags.0.name\n1,1,\n2,,a\n3,,\n"


def test_write_csv_takes_a_query(tmp_path):
    client, _, _ = toy()
    path = tmp_path / "posts.csv"
    assert write_csv(client.posts(limit=3), path) == 3
    assert [row["id"] for row in rows(path)] == ["p0", "p1", "p2"]


def test_write_csv_with_fixed_fields(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": 1, "b": 2, "c": 3}, {"a": 4}], path, fields=["c", "a"])
    assert path.read_text() == "c,a\n3,1\n,4\n"


def test_csv_fields_are_paths_into_each_item(tmp_path):
    path = tmp_path / "data.csv"
    text = "snippet.topLevelComment.snippet.textOriginal"
    fields = ["id", text, "snippet.tags", "snippet.tags.0", "sizes.75", "snippet.parent"]
    write_csv([THREAD, {"id": "t2", "snippet": {"tags": []}}], path, fields=fields)
    assert header(path) == fields
    assert rows(path) == [
        {
            "id": "t1",
            text: "First!",
            "snippet.tags": '["a", "b"]',
            "snippet.tags.0": "a",
            "sizes.75": "small.jpg",
            "snippet.parent": "",
        },
        {
            "id": "t2",
            text: "",
            "snippet.tags": "[]",
            "snippet.tags.0": "",
            "sizes.75": "",
            "snippet.parent": "",
        },
    ]


def test_csv_field_paths_use_the_separator(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": {"b.c": [5]}}], path, fields=["a/b.c/0"], separator="/")
    assert path.read_text() == "a/b.c/0\n5\n"
    write_csv(
        [{"created_at": 1, "user": {"id": 2}}],
        path,
        fields=["created_at", "user_id"],
        separator="_",
    )
    assert path.read_text() == "created_at,user_id\n1,2\n"


def test_csv_fields_take_keys_with_dots_as_they_are(tmp_path):
    path = tmp_path / "data.csv"
    items = [{"id": 1, "user": {"name": "ada", "tags": ["a"]}}]
    write_csv([flatten(item) for item in items], path, fields=["id", "user.name", "user.tags.0"])
    assert path.read_text() == "id,user.name,user.tags.0\n1,ada,a\n"
    selected = [{"id": 1, "snippet.videoId": "v1", "tags": ["a", "b"]}]
    write_csv(selected, path, fields=["id", "snippet.videoId", "tags"])
    assert path.read_text() == 'id,snippet.videoId,tags\n1,v1,"[""a"", ""b""]"\n'


def test_a_field_that_no_item_has_is_logged(tmp_path, caplog):
    path = tmp_path / "data.csv"
    with caplog.at_level(logging.WARNING, logger="socialreaper"):
        write_csv([{"id": 1, "user": None}], path, fields=["id", "user", "titel", "user.name"])
        write_csv([], tmp_path / "empty.csv", fields=["titel"])
    assert [record.getMessage() for record in caplog.records] == [
        f"{path}: no item written had anything at titel; check the path",
        f"{path}: no item written had anything at user.name; check the path",
    ]


def test_write_csv_without_flattening_or_headers(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": {"b": 1}, "c": [1, "é"]}], path, flat=False, headers=False)
    assert path.read_text(encoding="utf-8") == '"{""b"": 1}","[1, ""é""]"\n'


def test_append_without_headers_keeps_every_row_in_order(tmp_path):
    path = tmp_path / "data.csv"
    options = {"fields": ["id", "text"], "headers": False}
    write_csv([{"id": 1, "text": "a"}, {"id": 2, "text": "b"}, {"id": 3}], path, **options)
    write_csv([{"text": "d", "id": 4}], path, append=True, **options)
    write_csv([{"id": 5, "text": "e", "more": 1}], path, append=True, **options)
    assert path.read_text() == "1,a\n2,b\n3,\n4,d\n5,e\n"


@pytest.mark.parametrize(
    ("before", "problem"),
    [
        ("id,text\n1,a\n", None),
        ("id,text\n1,a", None),
        ("", None),
        (None, None),
        # What is under the header is not looked at.
        ("id,text\n1;2;3\n", None),
        ("text,id\na,1\n", "does not start with the header 'id,text'"),
        ("id,text,more\n1,a,b\n", "does not start with the header 'id,text'"),
        ("id;text\n1;a\n", "does not start with the header 'id,text'"),
        ("id,text\r\n1,a\r\n", "does not start with the header 'id,text'"),
        ("\ufeffid,text\n1,a\n", "does not start with the header 'id,text'"),
        ("some words", "does not start with the header 'id,text'"),
    ],
)
def test_append_to_a_csv_needs_the_same_header(tmp_path, temporary, before, problem):
    client, server, _ = toy()
    path = tmp_path / "data.csv"
    if before is not None:
        path.write_text(before, encoding="utf-8", newline="")
    fields = ["id", "text"]
    if problem is None:
        write_csv([{"text": "b", "id": 2, "new": 3}], path, fields=fields, append=True)
        start = before or "id,text\n"
        start += "" if start.endswith("\n") else "\n"
        assert path.read_text(encoding="utf-8") == f"{start}2,b\n"
        return
    with pytest.raises(ConfigurationError, match=problem):
        write_csv(client.posts(), path, fields=fields, append=True)
    assert path.read_text(encoding="utf-8") == before.replace("\r\n", "\n")
    assert (server.paths, list(temporary.iterdir())) == ([], [])


@pytest.mark.parametrize("headers", [True, False])
def test_append_to_a_csv_needs_fields(tmp_path, headers):
    client, server, _ = toy()
    path = tmp_path / "data.csv"
    for before in (None, "id\n1\n"):
        if before is not None:
            path.write_text(before)
        with pytest.raises(ConfigurationError, match=r"data\.csv needs fields"):
            write_csv(client.posts(), path, append=True, headers=headers)
    assert (server.paths, path.read_text()) == ([], "id\n1\n")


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


@pytest.mark.parametrize("before", ['{"id": 1}', '{"id": 1}\n', '{"id": 1}\r\n', "some words", ""])
def test_append_starts_a_line_and_looks_at_nothing_else(tmp_path, before):
    path = tmp_path / "data.jsonl"
    path.write_text(before, newline="")
    assert write_jsonl([], path, append=True) == 0
    assert path.read_bytes() == before.encode()
    with JsonlWriter(path, append=True) as out:
        out.write({"id": 2})
        out.write({"id": 3})
    start = before if not before or before.endswith("\n") else f"{before}\n"
    assert path.read_bytes() == f'{start}{{"id": 2}}\n{{"id": 3}}\n'.encode()


@pytest.mark.parametrize("encoding", ["utf-16", "cp1252"])
def test_append_takes_utf_8_only(tmp_path, encoding):
    path = tmp_path / "data"
    path.write_text("id\n1\n", encoding=encoding)
    before = path.read_bytes()
    with pytest.raises(ConfigurationError, match=f"only be added to in UTF-8, not in {encoding}"):
        JsonlWriter(path, append=True, encoding=encoding)
    with pytest.raises(ConfigurationError, match=f"only be added to in UTF-8, not in {encoding}"):
        CsvWriter(path, fields=["id"], append=True, encoding=encoding)
    assert path.read_bytes() == before
    # A new file can be in any encoding.
    write_csv([{"id": "\u00e9"}], path, encoding=encoding)
    assert path.read_text(encoding=encoding) == "id\n\u00e9\n"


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
    packed = b""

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
        elif self.path == "/packed":
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(self.packed)))
            self.end_headers()
            self.wfile.write(self.packed)
        elif self.path.partition("?")[0] == "/cut":
            # Announces more than it sends, as when the connection drops.
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            self.wfile.write(b"x" * 1000)
        else:
            status = self.path.partition("?")[0].removeprefix("/status/")
            self.send_response(int(status) if status.isdigit() else 404)
            self.send_header("Retry-After", "7")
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


def test_download_follows_redirects(tmp_path, file_server):
    assert download(f"{file_server}/moved", tmp_path / "b.png").exists()


def test_a_compressed_download_is_not_unpacked_in_memory(tmp_path, file_server, monkeypatch):
    size = 20_000_000
    monkeypatch.setattr(_Handler, "packed", gzip.compress(bytes(size)))
    tracemalloc.start()
    try:
        saved = download(f"{file_server}/packed", tmp_path / "zeros")
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert saved.stat().st_size == size
    assert peak < size / 2


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (204, ResponseError),
        (403, ForbiddenError),
        (404, NotFoundError),
        (429, RateLimitError),
        (503, ServerError),
    ],
)
def test_a_download_that_is_refused_raises_what_a_client_would(
    tmp_path, file_server, status, error
):
    with pytest.raises(error, match=rf"the download failed \(HTTP {status}.*/status/") as caught:
        download(f"{file_server}/status/{status}", tmp_path / "folder" / "c.png")
    assert type(caught.value) is error
    assert (caught.value.status, caught.value.retry_after) == (status, 7.0)
    assert list(tmp_path.iterdir()) == []


def test_a_download_that_fails_keeps_the_file_that_was_there(tmp_path, file_server):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"the earlier download")
    with pytest.raises(NetworkError, match="RemoteProtocolError") as caught:
        download(f"{file_server}/cut", path)
    assert caught.value.request is not None
    assert caught.value.request.url == f"{file_server}/cut"
    with pytest.raises(NotFoundError):
        download(f"{file_server}/missing", path)
    assert path.read_bytes() == b"the earlier download"
    assert list(tmp_path.iterdir()) == [path]


def test_the_errors_of_a_download_leave_out_the_query_of_the_url(tmp_path, file_server):
    for path in ("status/404", "cut"):
        with pytest.raises(ApiError) as caught:
            download(f"{file_server}/{path}?access_token=s3cret", tmp_path / "a.png")
        assert f"[GET {file_server}/{path}]" in str(caught.value)
        assert "s3cret" not in repr(caught.value.request) + str(caught.value)


@pytest.mark.parametrize(
    "url", ["https:///a.png", "https://:443/a.png", "https:a.png", "https://", "a.png"]
)
def test_a_download_from_a_url_without_a_host_is_refused_without_its_query(tmp_path, url):
    with pytest.raises(ConfigurationError, match="the URL has no host") as caught:
        download(f"{url}?access_token=s3cret", tmp_path / "a.png")
    assert "s3cret" not in str(caught.value)


def test_a_download_keeps_the_permissions_and_the_link_of_the_earlier_one(tmp_path, file_server):
    path, link = tmp_path / "video.mp4", tmp_path / "latest.mp4"
    path.write_bytes(b"the earlier download")
    path.chmod(0o600)
    link.symlink_to(path)
    download(f"{file_server}/image.png", link)
    assert link.is_symlink()
    assert path.read_bytes() == b"\x89PNG fake image bytes"
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


def test_a_download_with_no_answer_is_a_network_error(tmp_path):
    with pytest.raises(NetworkError, match="ConnectError"):
        download("http://127.0.0.1:1/image.png", tmp_path / "a.png")
    assert list(tmp_path.iterdir()) == []


# -- resumable queries -----------------------------------------------------

EVERYTHING = ["p0c0", "p0c1", "p1c0", "p1c1", "p2c0", "p2c1"]

WRITERS = [(write_jsonl, "items.jsonl"), (write_csv, "items.csv"), (write_json, "items.json")]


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


def test_the_checkpoint_of_a_csv_is_saved_once_the_rows_are_written(tmp_path):
    assert _interrupted(tmp_path, write_csv, "items.csv") == 4
    assert [row["id"] for row in rows(tmp_path / "items.csv")] == EVERYTHING


@pytest.mark.parametrize("fields", [None, ["id", "post"]])
def test_a_csv_without_headers_is_made_again_when_a_query_continues(tmp_path, fields):
    def write(query, path):
        return write_csv(query.select("id", "post"), path, fields=fields, headers=False)

    assert _interrupted(tmp_path, write, "items.csv") == 4
    lines = (tmp_path / "items.csv").read_text().splitlines()
    assert lines == [f"{name},{name[:2]}" for name in EVERYTHING]


def test_a_csv_gets_a_column_that_only_a_later_run_finds(tmp_path):
    client, server, _ = toy(ToyServer(posts=5), retry=Retry(attempts=0))
    server.posts[4] = {"new": 1, "id": "p4"}
    path = tmp_path / "posts.csv"
    query = client.posts().resumable(tmp_path / "progress.json")

    def write(stop: int | None = None) -> None:
        with CsvWriter(path, iterator=(iterator := iter(query))) as out:
            for post in iterator:
                out.write(post)
                if out.count == stop:
                    server.failures.append(500)

    with pytest.raises(ApiError):
        write(stop=2)
    assert header(path) == ["id", "title"]
    write()
    assert header(path) == ["id", "title", "new"]
    assert saved_ids(path) == [f"p{n}" for n in range(5)]


def test_a_selected_query_still_adds_to_its_file_when_it_continues(tmp_path):
    def write(query, path):
        return write_csv(query.select("id", parent="post"), path)

    assert _interrupted(tmp_path, write, "items.csv") == 4
    assert rows(tmp_path / "items.csv") == [{"id": name, "parent": name[:2]} for name in EVERYTHING]


def test_a_json_array_is_made_again_when_a_query_continues(tmp_path):
    assert _interrupted(tmp_path, write_json, "items.json") == 4
    assert [item["id"] for item in json.loads((tmp_path / "items.json").read_text())] == EVERYTHING


def _stopped_after_three(write, path):
    """The query, its requests, and the checkpoint of a run that wrote three of five posts."""
    client, server, _ = toy(ToyServer(posts=5, page_size=3), retry=Retry(attempts=0))
    query = client.posts()

    def fail_later(post):
        server.failures = [500]
        return post

    with pytest.raises(ApiError) as caught:
        write(query.map(fail_later), path)
    server.failures.clear()
    return query, server.paths, caught.value.checkpoint


@pytest.mark.parametrize(("write", "name"), WRITERS)
@pytest.mark.parametrize("finished", [False, True])
def test_the_rest_of_a_query_does_not_replace_what_the_file_has(tmp_path, write, name, finished):
    path = tmp_path / name
    query, requests, checkpoint = _stopped_after_three(write, path)
    before, sent = path.read_bytes(), len(requests)
    with pytest.raises(ConfigurationError, match=rf"{name} has something in it.*resumable\(\)"):
        write(query.resume(dict(DONE) if finished else checkpoint), path)
    assert path.read_bytes() == before
    assert len(requests) == sent


@pytest.mark.parametrize(("write", "name"), WRITERS)
def test_the_rest_of_a_query_goes_into_a_file_of_its_own(tmp_path, write, name):
    query, _, checkpoint = _stopped_after_three(write, tmp_path / name)
    empty = tmp_path / f"empty-{name}"
    empty.touch()
    for path in (empty, tmp_path / f"new-{name}"):
        assert write(query.resume(checkpoint), path) == 2
    # Without a checkpoint to go on from, the query gives everything again.
    assert write(query.resume(None), tmp_path / name) == 5


def test_the_rest_of_a_query_is_added_with_append(tmp_path):
    lines, table = tmp_path / "items.jsonl", tmp_path / "items.csv"
    query, _, checkpoint = _stopped_after_three(write_jsonl, lines)
    write_jsonl(query.resume(checkpoint), lines, append=True)
    assert saved_ids(lines) == [f"p{n}" for n in range(5)]

    write = partial(write_csv, fields=["id"])
    query, _, checkpoint = _stopped_after_three(write, table)
    write(query.resume(checkpoint), table, append=True)
    assert saved_ids(table) == [f"p{n}" for n in range(5)]


#: What a run of a collection does in a process of its own, killed after so many requests.
KILLED = """
import os
import sys
from pathlib import Path

from socialreaper import tools
from tests.toy import ToyServer, toy

when, number, write, name = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
client, server, _ = toy(ToyServer(posts=3, comments=4, page_size=2))
handler, real, replace = client._transport._handler, tools.LateFile.write, Path.replace
lines = []


def handle(request):
    if when == "request" and len(server.paths) == number:
        os._exit(9)
    return handler(request)


def write_line(self, text):
    lines.append(text)
    if when == "half a line" and len(lines) == number:
        real(self, text[:5])
        os._exit(9)
    real(self, text)
    if when == "line" and len(lines) == number:
        os._exit(9)


def replace_file(self, target):
    last = Path(target).name == name
    if last and when == "before the output":
        os._exit(9)
    replace(self, target)
    if last and when == "after the output":
        os._exit(9)


client._transport._handler = handle
tools.LateFile.write = write_line
Path.replace = replace_file
query = client.posts().comments().resumable("run.checkpoint", every=0)
getattr(tools, write)(query, name)
"""


def _killed(tmp_path: Path, *argv: object) -> None:
    result = subprocess.run(  # noqa: S603 - runs this interpreter
        [sys.executable, "-c", KILLED, *map(str, argv)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 9, result.stderr


#: The ids of the items that the script above collects.
KILLED_IDS = [f"p{post}c{comment}" for post in range(3) for comment in range(4)]


@pytest.mark.parametrize(("write", "name"), WRITERS)
@pytest.mark.parametrize("when", ["request", "line", "half a line"])
def test_runs_that_are_killed_outright_give_every_item_once(tmp_path, write, name, when):
    for number in (4, 3, 1):
        _killed(tmp_path, when, number, write.__name__, name)
        assert json.loads((tmp_path / "run.checkpoint").read_text())["ended"] is None
    client, _, _ = toy(ToyServer(posts=3, comments=4, page_size=2))
    query = client.posts().comments().resumable(tmp_path / "run.checkpoint")
    # The killed runs kept some of the items.
    assert 0 < write(query, tmp_path / name) < 12
    assert saved_ids(tmp_path / name) == KILLED_IDS


@pytest.mark.parametrize(("write", "name"), WRITERS[1:])
@pytest.mark.parametrize("when", ["before the output", "after the output"])
def test_a_run_killed_while_it_replaces_its_output_is_finished_by_the_next(
    tmp_path, write, name, when
):
    _killed(tmp_path, when, 0, write.__name__, name)
    assert (tmp_path / name).exists() == (when == "after the output")
    client, server, _ = toy(ToyServer(posts=3, comments=4, page_size=2))
    query = client.posts().comments().resumable(tmp_path / "run.checkpoint")
    for _ in range(2):
        assert write(query, tmp_path / name) == 0
        assert saved_ids(tmp_path / name) == KILLED_IDS
    assert server.paths == []


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("writer", [CsvWriter, JsonlWriter])
def test_a_writer_keeps_the_checkpoint_of_the_iterator_it_is_given(tmp_path, asynchronous, writer):
    progress = tmp_path / "posts.checkpoint"
    path = tmp_path / ("posts.csv" if writer is CsvWriter else "posts.jsonl")
    client, server, _ = toy(ToyServer(posts=10, page_size=5), retry=Retry(attempts=0))

    async def collect(stop: int | None = None) -> None:
        query = client.posts().resumable(progress, every=0)
        iterator = aiter(query) if asynchronous else iter(query)
        with writer(path, append=query.continuing, iterator=iterator) as out:
            while True:
                try:
                    post = await anext(iterator) if asynchronous else next(iterator)
                except (StopIteration, StopAsyncIteration):
                    break
                out.write(post)
                if out.count == stop:
                    server.failures.append(500)

    with pytest.raises(ApiError):
        asyncio.run(collect(stop=5))
    assert json.loads(progress.read_text())["items"] == 5
    assert saved_ids(path) == [f"p{n}" for n in range(5)]
    asyncio.run(collect())
    assert saved_ids(path) == [f"p{n}" for n in range(10)]


@pytest.mark.parametrize("writer", [CsvWriter, JsonlWriter])
def test_the_item_that_a_loop_failed_on_comes_again(tmp_path, writer):
    client, _, _ = toy()
    path = tmp_path / ("posts.csv" if writer is CsvWriter else "posts.jsonl")
    query = client.posts().resumable(tmp_path / "progress.json")

    def copy(stop: str | None = None) -> list[str]:
        iterator, seen = iter(query), []
        with writer(path, iterator=iterator) as out:
            for post in iterator:
                out.write(post)
                seen.append(post["id"])
                if post["id"] == stop:
                    raise RuntimeError("failed after the item was written")
        return seen

    with pytest.raises(RuntimeError):
        copy("p2")
    assert saved_ids(path) == ["p0", "p1"]
    assert copy() == ["p2", "p3", "p4"]
    assert saved_ids(path) == [f"p{n}" for n in range(5)]


def test_an_iterator_has_one_writer(tmp_path):
    iterator = iter(toy()[0].posts().resumable(tmp_path / "progress.json"))
    with (
        JsonlWriter(tmp_path / "a.jsonl", iterator=iterator),
        pytest.raises(ConfigurationError, match="has a writer already"),
    ):
        JsonlWriter(tmp_path / "b.jsonl", iterator=iterator)


@pytest.mark.parametrize("writer", [CsvWriter, JsonlWriter])
def test_a_query_with_a_checkpoint_needs_an_output_of_its_own(tmp_path, writer):
    client, server, _ = toy()
    path = tmp_path / "posts"
    path.write_text("id\nold\n")
    iterator = iter(client.posts().resumable(tmp_path / "progress.json"))
    options = {"fields": ["id"]} if writer is CsvWriter else {}
    with pytest.raises(ConfigurationError, match="cannot add to"):
        writer(path, append=True, iterator=iterator, **options)
    assert (server.paths, path.read_text()) == ([], "id\nold\n")


# -- an output that is not as the last run left it -----------------------------------


def _stopped(tmp_path, write, name):
    """A collection that failed half way, with what continues it."""
    client, server, _ = toy(ToyServer(posts=3, comments=2), retry=Retry(attempts=0))
    server.broken.add("p1")
    query = client.posts().comments().resumable(tmp_path / "progress.json")
    path = tmp_path / name
    with pytest.raises(NotFoundError):
        write(query, path)
    server.broken.clear()
    server.paths.clear()
    return query, path, server


@pytest.mark.parametrize(("write", "name"), WRITERS)
@pytest.mark.parametrize("change", ["longer", "shorter"])
def test_an_output_that_something_else_changed_is_refused(tmp_path, write, name, change):
    query, path, server = _stopped(tmp_path, write, name)
    before = path.read_text()
    after = f"{before}more\n" if change == "longer" else before[:-3]
    path.write_text(after, newline="")
    with pytest.raises(ConfigurationError, match=r"is not as the last run with .* left it"):
        write(query, path)
    assert (server.paths, path.read_text()) == ([], after)
    path.write_text(before, newline="")
    assert write(query, path) == 4
    assert saved_ids(path) == EVERYTHING


@pytest.mark.parametrize(("write", "name"), WRITERS)
@pytest.mark.parametrize("instead", ["gone", "a new name", "a new name that is taken"])
def test_an_output_that_is_gone_or_has_a_new_name(tmp_path, write, name, instead):
    query, path, server = _stopped(tmp_path, write, name)
    if instead == "gone":
        path.unlink()
    else:
        path = tmp_path / f"new-{name}"
    if instead == "a new name that is taken":
        path.write_text("old")
        with pytest.raises(ConfigurationError, match=r"is not as the last run with .* left it"):
            write(query, path)
        assert (server.paths, path.read_text()) == ([], "old")
        return
    assert write(query, path) == 4
    # Only what waits beside the checkpoint file is there to be written again.
    assert saved_ids(path) == (EVERYTHING[2:] if write is write_jsonl else EVERYTHING)


def test_what_a_killed_run_wrote_after_its_checkpoint_is_taken_off(tmp_path, caplog):
    query, path, _ = _stopped(tmp_path, write_jsonl, "items.jsonl")
    progress = tmp_path / "progress.json"
    before = path.read_text()
    more = '{"id": "p1c0"}\n{"id'
    path.write_text(before + more, newline="")
    saved = json.loads(progress.read_text())
    # Only a run that was killed leaves its reason out.
    with pytest.raises(ConfigurationError, match="is not as the last run"):
        write_jsonl(query, path)
    progress.write_text(json.dumps({**saved, "ended": None}))
    caplog.clear()
    assert write_jsonl(query, path) == 4
    assert saved_ids(path) == EVERYTHING
    assert caplog.messages == [
        f"{path}: took off the last {len(more)} bytes, which a run wrote after its last "
        "checkpoint and before it was killed. This run collects those items again."
    ]


def test_a_file_that_does_not_end_a_line_where_the_checkpoint_says_is_not_cut(tmp_path):
    query, path, _ = _stopped(tmp_path, write_jsonl, "items.jsonl")
    progress = tmp_path / "progress.json"
    progress.write_text(json.dumps({**json.loads(progress.read_text()), "ended": None}))
    text = path.read_text().rstrip("\n") + ", and something else\n"
    path.write_text(text)
    with pytest.raises(ConfigurationError, match="is not as the last run"):
        write_jsonl(query, path)
    assert path.read_text() == text


@pytest.mark.parametrize(("write", "name"), WRITERS[1:])
def test_rows_that_are_gone_or_changed_are_refused(tmp_path, write, name):
    query, path, server = _stopped(tmp_path, write, name)
    waiting = tmp_path / "progress.json.rows.jsonl"
    before = path.read_bytes()
    waiting.write_text(waiting.read_text()[:-4])
    for _ in range(2):
        with pytest.raises(ConfigurationError, match=r"rows\.jsonl is not as the last run"):
            write(query, path)
        waiting.unlink(missing_ok=True)
    assert (server.paths, path.read_bytes()) == ([], before)


# -- runs that fail ------------------------------------------------------------


def _raises(error: BaseException) -> Callable[..., NoReturn]:
    def fail(*args: object, **options: object) -> NoReturn:
        raise error

    return fail


def saved_ids(path: Path) -> list[str]:
    if path.suffix == ".csv":
        return [row["id"] for row in rows(path)]
    text = path.read_text()
    items = json.loads(text) if path.suffix == ".json" else map(json.loads, text.splitlines())
    return [item["id"] for item in items]


@pytest.mark.parametrize(("write", "name"), WRITERS)
@pytest.mark.parametrize("failure", [ApiError, KeyboardInterrupt])
def test_a_run_that_fails_before_its_first_item_leaves_the_file(tmp_path, write, name, failure):
    client, _, _ = toy(retry=Retry(attempts=0))
    path = tmp_path / name
    write(client.posts(), path)
    before = path.read_bytes()

    def fail(request):
        if failure is KeyboardInterrupt:
            raise KeyboardInterrupt
        return json_response({"error": {"message": "expired"}}, 401)

    client._transport._handler = fail
    with pytest.raises(failure):
        write(client.posts(), path)
    assert path.read_bytes() == before
    # A file that was not there is not made.
    with pytest.raises(failure):
        write(client.posts(), tmp_path / f"new-{name}")
    assert [file.name for file in tmp_path.iterdir()] == [name]


@pytest.mark.parametrize(("write", "name"), WRITERS)
def test_a_run_that_fails_after_some_items_writes_them(tmp_path, write, name):
    client, server, _ = toy(ToyServer(posts=3, comments=2), retry=Retry(attempts=0))
    path = tmp_path / name
    write(client.posts(), path)
    server.broken.add("p1")
    with pytest.raises(NotFoundError):
        write(client.posts().comments(), path)
    assert saved_ids(path) == ["p0c0", "p0c1"]


@pytest.mark.parametrize(
    ("write", "name", "empty"),
    [(write_jsonl, "x.jsonl", ""), (write_csv, "x.csv", "\n"), (write_json, "x.json", "[]\n")],
)
def test_a_run_that_ends_without_items_empties_the_file(tmp_path, write, name, empty):
    client, server, _ = toy()
    write(client.posts(), tmp_path / name)
    server.posts.clear()
    assert write(client.posts(), tmp_path / name) == 0
    assert (tmp_path / name).read_text() == empty


@pytest.mark.parametrize(("write", "name"), WRITERS)
def test_a_query_adds_to_a_file_only_once_earlier_runs_gave_items(tmp_path, write, name):
    client, server, _ = toy(ToyServer(posts=3, comments=2), retry=Retry(attempts=0))
    path, progress = tmp_path / name, tmp_path / "progress.json"
    write([{"id": "old"}], path)
    before = path.read_bytes()
    query = client.posts().comments().resumable(progress)
    for _ in range(2):
        server.failures.append(500)
        with pytest.raises(ApiError):
            write(query, path)
        assert path.read_bytes() == before
        assert json.loads(progress.read_text())["items"] == 0
        assert not query.continuing
    server.broken.add("p1")
    with pytest.raises(NotFoundError):
        write(query, path)
    assert saved_ids(path) == EVERYTHING[:2]
    assert query.continuing
    # Another failure before a new item changes nothing.
    before = path.read_bytes()
    with pytest.raises(NotFoundError):
        write(query, path)
    assert path.read_bytes() == before
    server.broken.clear()
    assert write(query, path) == 4
    assert saved_ids(path) == EVERYTHING


@pytest.mark.parametrize(("write", "name"), WRITERS)
def test_a_checkpoint_without_items_is_resumed_and_the_file_replaced(tmp_path, write, name):
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    path, progress = tmp_path / name, tmp_path / "progress.json"
    write([{"id": "old"}], path)
    query = client.posts().comments().resumable(progress)
    iterator = iter(query)
    next(iterator), next(iterator)
    iterator.save_checkpoint()
    # A checkpoint can move on without items, such as past parents that have none.
    progress.write_text(json.dumps({**json.loads(progress.read_text()), "items": 0}))
    assert not query.continuing
    assert write(query, path) == 4
    assert saved_ids(path) == EVERYTHING[2:]


@pytest.mark.parametrize(("write", "name"), WRITERS)
def test_a_finished_query_without_items_leaves_what_others_wrote(tmp_path, write, name):
    client, _, _ = toy(ToyServer(posts=0))
    path = tmp_path / name
    query = client.posts().resumable(tmp_path / "progress.json")
    assert write(query, path) == 0
    # A script that puts another query's items into the same file, run again.
    write([{"id": "other"}], path)
    assert query.continuing
    assert write(query, path) == 0
    assert saved_ids(path) == ["other"]


@pytest.mark.parametrize("text", ["", "not json", "[]", "{}", '{"items": null}'])
def test_a_file_that_is_no_checkpoint_file_is_nothing_to_continue(tmp_path, text):
    path, progress = tmp_path / "items.jsonl", tmp_path / "progress.json"
    path.write_text("old")
    progress.write_text(text)
    query = toy()[0].posts().resumable(progress)
    assert not query.continuing
    with pytest.raises(ConfigurationError, match="not a checkpoint file"):
        write_jsonl(query, path)
    assert path.read_text() == "old"


@pytest.mark.parametrize("writer", [JsonlWriter, CsvWriter])
@pytest.mark.parametrize("append", [False, True])
def test_a_with_block_that_fails_before_the_first_write_leaves_the_file(tmp_path, writer, append):
    path = tmp_path / "items"
    options = {"fields": ["id"]} if writer is CsvWriter else {}

    def block(count: int) -> None:
        with writer(path, append=append, **options) as out:
            for number in range(count):
                out.write({"id": number})
            raise RuntimeError("failed")

    with pytest.raises(RuntimeError):
        block(0)
    assert not path.exists()
    path.write_text("id\n", newline="")
    with pytest.raises(RuntimeError):
        block(0)
    assert path.read_text() == "id\n"
    with pytest.raises(RuntimeError):
        block(2)
    new = "0\n1\n" if writer is CsvWriter else '{"id": 0}\n{"id": 1}\n'
    header_row = "id\n" if append or writer is CsvWriter else ""
    assert path.read_text() == header_row + new


@pytest.mark.parametrize(("writer", "empty"), [(JsonlWriter, ""), (CsvWriter, "\n")])
def test_closing_a_writer_without_items_empties_the_file(tmp_path, writer, empty):
    path = tmp_path / "items"
    path.write_text("old\n")
    out = writer(path)
    assert path.read_text() == "old\n"
    out.close()
    out.close()
    assert path.read_text() == empty
    path.write_text("id\n", newline="")
    options = {"fields": ["id"]} if writer is CsvWriter else {}
    writer(path, append=True, **options).close()
    assert path.read_text() == "id\n"


def test_an_item_that_cannot_be_written_as_json_leaves_the_file(tmp_path):
    path = tmp_path / "items.jsonl"
    path.write_text("old")
    with pytest.raises(TypeError):
        write_jsonl([{"a": object()}], path)
    assert path.read_text() == "old"


def _read_only(folder: Path) -> Path:
    folder.mkdir()
    folder.chmod(0o500)
    if os.access(folder, os.W_OK):
        pytest.skip("this user can write anywhere")
    return folder / "items.jsonl"


def _read_only_file(folder: Path) -> Path:
    folder.mkdir()
    path = folder / "items.jsonl"
    path.write_text("old")
    path.chmod(0o400)
    if os.access(path, os.W_OK):
        pytest.skip("this user can write anywhere")
    return path


def _directory(folder: Path) -> Path:
    (folder / "items.jsonl").mkdir(parents=True)
    return folder / "items.jsonl"


@pytest.mark.parametrize("write", [write_jsonl, write_csv, write_json])
@pytest.mark.parametrize("make", [_read_only, _read_only_file, _directory])
def test_a_file_that_cannot_be_written_is_an_error_before_any_request(tmp_path, make, write):
    client, server, _ = toy()
    path = make(tmp_path / "out")
    with pytest.raises(OSError, match=r"items\.jsonl") as caught:
        write(client.posts(), path)
    assert isinstance(caught.value, (PermissionError, IsADirectoryError))
    assert server.paths == []
    path.parent.chmod(0o700)
    assert [file.name for file in path.parent.iterdir()] in ([], ["items.jsonl"])


# -- a disk that is full ----------------------------------------------


@pytest.mark.parametrize("before", [None, "", '{"id": 0}', '{"id": 0}\n'])
def test_an_item_that_is_written_in_part_is_taken_back(tmp_path, small_disk, before):
    path = tmp_path / "items.jsonl"
    if before is not None:
        path.write_text(before, newline="")
    out = JsonlWriter(path, append=before is not None)
    small_disk.room = 9
    with pytest.raises(OSError, match="No space left on device"):
        out.write({"id": 1})
    assert path.read_text() == (before or "")
    # Whoever catches the error can make some room and go on.
    small_disk.room = 1000
    out.write({"id": 2})
    small_disk.room = 5
    with pytest.raises(OSError, match="No space left on device"):
        out.write({"id": 3})
    small_disk.room = 1000
    out.close()
    lines = [before.strip()] if before else []
    assert path.read_text().splitlines() == [*lines, '{"id": 2}']
    assert out.count == 1


def test_what_is_added_by_others_stays_when_an_item_is_taken_back(tmp_path, small_disk):
    path = tmp_path / "items.jsonl"
    with JsonlWriter(path, append=True) as one, JsonlWriter(path, append=True) as other:
        one.write({"id": 1})
        other.write({"id": 2})
        small_disk.room = 5
        with pytest.raises(OSError, match="No space left on device"):
            one.write({"id": 3})
    assert saved_ids(path) == [1, 2]


def test_an_item_over_a_real_limit_is_taken_back(tmp_path):
    pytest.importorskip("resource")
    # The limit is for a whole process, so this needs one of its own.
    script = """
        import resource
        from socialreaper.tools import JsonlWriter

        out = JsonlWriter("items.jsonl")
        out.write({"id": 1})
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        resource.setrlimit(resource.RLIMIT_FSIZE, (20, hard))
        try:
            out.write({"id": 2, "text": "too long"})
        except OSError as exc:
            print(exc.strerror)
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
        out.close()
    """
    result = subprocess.run(  # noqa: S603 - runs this interpreter
        [sys.executable, "-c", textwrap.dedent(script)],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (result.stdout, result.stderr) == ("File too large\n", "")
    assert (tmp_path / "items.jsonl").read_bytes() == b'{"id": 1}\n'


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
    write_csv([{"id": "p3", "text": CUT, "more": 1}], path, fields=["id", "text"], append=True)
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


def test_write_json_writes_the_items_before_one_that_json_cannot_hold(tmp_path, temporary):
    path = tmp_path / "items.json"
    write_json([{"a": 1}], path)
    with pytest.raises(TypeError, match="not JSON serializable"):
        write_json([{"b": object()}], path)
    assert json.loads(path.read_text()) == [{"a": 1}]
    with pytest.raises(TypeError, match="not JSON serializable"):
        write_json([{"a": 2}, {"b": object()}], path)
    assert json.loads(path.read_text()) == [{"a": 2}]
    assert [file.name for file in tmp_path.iterdir()] == ["items.json"]
    assert list(temporary.iterdir()) == []


def test_a_cell_holds_what_json_cannot(tmp_path):
    day, path = date(2026, 12, 22), tmp_path / "items.csv"
    write_csv([{"day": day, 1: True, "more": MappingProxyType({"days": (day,)})}], path)
    assert path.read_text() == 'day,1,more.days\n2026-12-22,True,"[""2026-12-22""]"\n'


def _no_room(*args: object, **options: object) -> NoReturn:
    raise OSError(errno.ENOSPC, "No space left on device")


HELD = [(write_csv, "posts.csv", "rows"), (write_json, "posts.json", "items")]


@pytest.mark.parametrize(("write", "name", "what"), HELD)
@pytest.mark.parametrize("resumable", [False, True])
def test_what_cannot_be_written_is_kept_in_a_file_that_the_error_names(
    tmp_path, monkeypatch, temporary, write, name, what, resumable
):
    client, server, _ = toy(ToyServer(posts=2))
    server.posts[0] |= {"title": CUT, "tags": ["a", "b"]}
    path, progress = tmp_path / name, tmp_path / "progress.json"
    query = client.posts().resumable(progress) if resumable else client.posts()
    path.write_text("old")
    with monkeypatch.context() as patch:
        patch.setattr(tools, "replacing", _no_room)
        with pytest.raises(OSError, match="No space left on device") as caught:
            write(query, path)
    [kept] = [tmp_path / "progress.json.rows.jsonl"] if resumable else temporary.iterdir()
    assert (caught.value.errno, caught.value.filename) == (errno.ENOSPC, str(path))
    assert f"(the {what} are in {kept})" in str(caught.value)
    assert [json.loads(line) for line in kept.read_text().splitlines()] == [
        {"id": "p0", "title": CUT, "tags": ["a", "b"]},
        {"id": "p1", "title": "Post 1"},
    ]
    if os.name == "posix" and not resumable:
        assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert path.read_text() == "old"
    # The next run of a resumable query only has the file to write.
    server.paths.clear()
    assert write(query, path) == (0 if resumable else 2)
    assert len(server.paths) == (0 if resumable else 1)
    assert saved_ids(path) == ["p0", "p1"]
    assert list(temporary.iterdir()) == ([] if resumable else [kept])


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="needs /dev/full")
@pytest.mark.parametrize("write", [write_csv, write_json])
def test_what_a_full_device_does_not_take_is_kept(temporary, write):
    with pytest.raises(OSError, match="No space left on device") as caught:
        write([{"id": 1}], "/dev/full")
    [kept] = temporary.iterdir()
    assert str(kept) in str(caught.value)
    assert kept.read_text() == '{"id": 1}\n'


@pytest.mark.parametrize("write", [write_csv, write_json])
def test_a_run_without_items_has_nothing_to_keep(tmp_path, monkeypatch, temporary, write):
    monkeypatch.setattr(tools, "replacing", _no_room)
    with pytest.raises(OSError, match=r"No space left on device$"):
        write([], tmp_path / "items")
    assert list(temporary.iterdir()) == []


@pytest.mark.parametrize("write", [write_csv, write_json])
def test_a_reader_that_has_had_enough_leaves_nothing_behind(
    tmp_path, monkeypatch, temporary, write
):
    monkeypatch.setattr(tools, "replacing", _raises(BrokenPipeError()))
    with pytest.raises(BrokenPipeError):
        write([{"id": 1}], tmp_path / "items")
    assert list(temporary.iterdir()) == []


@pytest.mark.parametrize("write", [write_csv, write_json])
def test_ctrl_c_while_the_output_is_written_says_where_the_items_are(
    tmp_path, monkeypatch, temporary, write
):
    monkeypatch.setattr(tools, "replacing", _raises(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt) as caught:
        write([{"id": 1}], tmp_path / "items")
    [kept] = temporary.iterdir()
    assert str(kept) in caught.value.__notes__[-1]
    assert kept.read_text() == '{"id": 1}\n'


@pytest.mark.parametrize("failure", [OSError(errno.ENOSPC, "No space"), KeyboardInterrupt()])
@pytest.mark.parametrize("resumable", [False, True])
def test_rows_that_are_written_in_part_are_taken_back(
    tmp_path, monkeypatch, temporary, failure, resumable
):
    client, _, _ = toy(ToyServer(posts=3, comments=2))
    path = tmp_path / "items.csv"
    fields = ["id", "post"]
    if resumable:
        query, path, _ = _stopped(tmp_path, partial(write_csv, fields=fields), path.name)
    else:
        query = client.posts().comments()
        path.write_text("id,post\nold,p\n", newline="")
    before = path.read_bytes()

    class Stops(csv.DictWriter):
        def writerows(self, rows):
            self.writerow(next(iter(rows)))
            raise failure

    with monkeypatch.context() as patch:
        patch.setattr(csv, "DictWriter", Stops)
        with pytest.raises(type(failure)):
            write_csv(query, path, fields=fields, append=not resumable)
    assert path.read_bytes() == before
    if not resumable:
        [kept] = temporary.iterdir()
        assert saved_ids(kept) == EVERYTHING
    assert write_csv(query, path, fields=fields, append=not resumable) == (0 if resumable else 6)
    assert saved_ids(path) == (EVERYTHING if resumable else ["old", *EVERYTHING])


def test_a_full_temporary_directory_is_named_and_the_rows_before_are_written(
    tmp_path, small_temporary
):
    client, _, _ = toy()
    path = tmp_path / "posts.csv"
    with pytest.raises(OSError, match="No space left on device") as caught:
        write_csv(client.posts(), path)
    assert Path(caught.value.filename).parent == small_temporary
    assert f"the rows for {path} wait there" in str(caught.value)
    assert "TMPDIR can name another directory" in str(caught.value)
    # Room for two rows and a part of the third.
    assert saved_ids(path) == ["p0", "p1"]


def test_a_full_disk_beside_the_checkpoint_loses_nothing(tmp_path, small_disk):
    client, _, _ = toy()
    path = tmp_path / "posts.csv"
    query = client.posts().resumable(tmp_path / "progress.json")
    room, small_disk.room = small_disk.room, 80
    with pytest.raises(OSError, match="No space left on device") as caught:
        write_csv(query, path)
    assert caught.value.filename == str(tmp_path / "progress.json.rows.jsonl")
    assert "TMPDIR" not in str(caught.value)
    assert saved_ids(path) == ["p0", "p1"]
    small_disk.room = room
    assert write_csv(query, path) == 3
    assert saved_ids(path) == [f"p{n}" for n in range(5)]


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
