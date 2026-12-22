"""Output helpers."""

from __future__ import annotations

import asyncio
import contextlib
import csv
import errno
import http.server
import io
import json
import logging
import os
import stat
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import NoReturn

import pytest

from socialreaper import (
    ApiError,
    ConfigurationError,
    NetworkError,
    NotFoundError,
    Retry,
    tools,
)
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


def test_append_without_headers_needs_fields_that_match_the_file(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"id": 1, "text": "a"}], path, headers=False)
    before = path.read_bytes()
    with pytest.raises(ConfigurationError, match="no header row"):
        write_csv([{"id": 2, "text": "b"}], path, append=True, headers=False)
    with pytest.raises(ConfigurationError, match="2 columns but fields names 3"):
        write_csv([{"id": 2}], path, fields=["id", "text", "more"], append=True, headers=False)
    assert path.read_bytes() == before
    # Without a file there is nothing to match.
    write_csv([{"id": 1}], tmp_path / "new.csv", append=True, headers=False)
    assert (tmp_path / "new.csv").read_text() == "1\n"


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


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-16-be", "cp1252"])
@pytest.mark.parametrize("end", ["", "\n", "\r\n"])
def test_append_starts_a_line_whether_or_not_the_file_ends_with_one(tmp_path, encoding, end):
    def read() -> list[str]:
        return path.read_text(encoding=encoding).splitlines()

    # A file saved by hand can end without a newline.
    path = tmp_path / "data.csv"
    path.write_text(f"id,text\n1,é{end}", encoding=encoding, newline="")
    write_csv([], path, append=True, encoding=encoding)
    assert read() == ["id,text", "1,é"]
    write_csv([{"id": 2, "text": "b"}], path, append=True, encoding=encoding)
    assert read() == ["id,text", "1,é", "2,b"]

    path = tmp_path / "data.jsonl"
    path.write_text(f'{{"id": 1}}{end}', encoding=encoding, newline="")
    with JsonlWriter(path, append=True, encoding=encoding) as out:
        out.write({"id": 2})
        out.write({"id": 3})
    assert read() == ['{"id": 1}', '{"id": 2}', '{"id": 3}']


@pytest.mark.parametrize("encoding", ["utf-16", "utf-32"])
@pytest.mark.parametrize("order", ["-le", "-be"])
@pytest.mark.parametrize("end", ["", "\n"])
def test_append_follows_the_byte_order_mark_of_the_file(tmp_path, encoding, order, end):
    def marked(text: str) -> bytes:
        return f"\ufeff{text}".encode(encoding + order)

    path = tmp_path / "data.csv"
    path.write_bytes(marked(f"id,text\n1,é{end}"))
    write_csv([{"id": 2, "text": "b"}], path, append=True, encoding=encoding)
    write_csv([{"id": 3, "text": "c"}], path, append=True, encoding=encoding)
    assert path.read_bytes() == marked("id,text\n1,é\n2,b\n3,c\n")
    # A new column rewrites the whole file, in the order of a new one.
    write_csv([{"id": 4, "more": "x"}], path, append=True, encoding=encoding)
    text = "id,text,more\n1,é,\n2,b,\n3,c,\n4,,x\n"
    assert path.read_bytes() == text.encode(encoding)

    path = tmp_path / "data.jsonl"
    path.write_bytes(marked(f'{{"id": 1}}{end}'))
    with JsonlWriter(path, append=True, encoding=encoding) as out:
        out.write({"id": 2})
        out.write({"id": 3})
    assert path.read_bytes() == marked('{"id": 1}\n{"id": 2}\n{"id": 3}\n')


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_append_writes_one_byte_order_mark_and_no_empty_line(tmp_path, encoding):
    path = tmp_path / "data.jsonl"
    # There is no file, an empty one, and one that an editor saved without any text.
    for before in (None, b"", "".encode(encoding)):
        if before is not None:
            path.write_bytes(before)
        for number in (1, 2):
            with JsonlWriter(path, append=True, encoding=encoding) as out:
                out.write({"id": number})
        assert path.read_bytes() == '{"id": 1}\n{"id": 2}\n'.encode(encoding), before


def test_append_to_a_file_without_the_byte_order_mark_of_its_encoding(tmp_path):
    path = tmp_path / "data.jsonl"
    native = "utf-16-le" if sys.byteorder == "little" else "utf-16-be"
    path.write_bytes('{"id": 1}\n'.encode(native))
    with JsonlWriter(path, append=True, encoding="utf-16") as out:
        out.write({"id": 2})
    assert path.read_bytes() == '{"id": 1}\n{"id": 2}\n'.encode(native)


def test_append_to_a_file_that_cannot_be_read(tmp_path):
    path = tmp_path / "log.jsonl"
    path.write_text('{"id": 1}\n')
    path.chmod(0o200)
    write_jsonl([{"id": 2}], path, append=True)
    path.chmod(0o600)
    assert path.read_text() == '{"id": 1}\n{"id": 2}\n'


@pytest.mark.parametrize("rows_before", [0, 3000])
@pytest.mark.parametrize(
    ("written", "encoding"),
    [("cp1252", "utf-8"), ("utf-16", "utf-8"), ("utf-16-le", "utf-16"), ("utf-8", "utf-16")],
)
def test_append_refuses_a_file_in_another_encoding_before_any_request(
    tmp_path, temporary, written, encoding, rows_before
):
    client, server, _ = toy()
    path = tmp_path / "posts.csv"
    path.write_bytes(("id,title\n" + "p,plain\n" * rows_before + "p,\u00e9\n").encode(written))
    before = path.read_bytes()
    with pytest.raises(ConfigurationError) as caught:
        write_csv(client.posts(), path, append=True, encoding=encoding)
    name = encoding.upper()
    assert str(caught.value) == (
        f"{path} is not in {name}, so no rows can be added to it; convert it to {name}, "
        "or give the encoding that it is in as encoding="
    )
    assert (server.paths, path.read_bytes(), list(temporary.iterdir())) == ([], before, [])
    assert write_csv(client.posts(), path, append=True, encoding=written) == 5
    assert path.read_text(encoding=written).count("\n") == rows_before + 7


def test_append_reads_the_whole_file_in_pieces(tmp_path):
    path = tmp_path / "data.csv"
    # The two bytes of the letter are in different pieces.
    start = "id,text\n1,"
    text = start + "a" * (2**20 - len(start) - 1) + "\u00e9"
    path.write_text(text + "\n", encoding="utf-8", newline="")
    write_csv([{"id": 2, "text": "b"}], path, append=True)
    assert path.read_text(encoding="utf-8") == text + "\n2,b\n"
    # Half of a letter at the end.
    path.write_bytes(text.encode()[:-1])
    with pytest.raises(ConfigurationError, match="is not in UTF-8"):
        write_csv([{"id": 2, "text": "b"}], path, append=True)


def test_append_with_new_columns_rewrites_the_file(tmp_path):
    path = tmp_path / "data.csv"
    write_csv([{"a": 1, "b": 2}], path)
    write_csv([{"a": 3, "c": 9}], path, append=True)
    assert header(path) == ["a", "b", "c"]
    assert rows(path) == [{"a": "1", "b": "2", "c": ""}, {"a": "3", "b": "", "c": "9"}]


def test_append_to_a_csv_with_a_column_for_each_list_position(tmp_path):
    # What 2.0.0b1 and 1.x wrote.
    path = tmp_path / "data.csv"
    path.write_text('id,tags.0,tags.1,user.name\n1,a,"b, c",ada\n2,d,,\n')
    write_csv([{"id": 3, "tags": ["e", "f", "g"], "user": {"name": "bob"}}], path, append=True)
    assert header(path) == ["id", "tags.0", "tags.1", "user.name", "tags"]
    added = {"tags": ""}
    assert rows(path) == [
        {"id": "1", "tags.0": "a", "tags.1": "b, c", "user.name": "ada", **added},
        {"id": "2", "tags.0": "d", "tags.1": "", "user.name": "", **added},
        {
            "id": "3",
            "tags.0": "",
            "tags.1": "",
            "user.name": "bob",
            "tags": '["e", "f", "g"]',
        },
    ]


@pytest.mark.parametrize("headers", [True, False])
def test_append_to_a_csv_with_a_very_long_cell(tmp_path, headers):
    # The csv module reads no cell over 128 KiB unless told to.
    path = tmp_path / "data.csv"
    limit = csv.field_size_limit()
    kids = list(range(10**7, 10**7 + 20_000))
    fields = None if headers else ["id", "kids"]
    write_csv([{"id": 1, "kids": kids}], path, fields=fields, headers=headers)
    more = {"id": 2, "kids": [], "new": "x"}
    write_csv([more], path, fields=fields, headers=headers, append=True)
    assert csv.field_size_limit() == limit
    text = path.read_text()
    assert json.dumps(kids) in text
    assert text.endswith("\n2,[],x\n" if headers else "\n2,[]\n")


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
        elif self.path == "/cut":
            # Announces more than it sends, as when the connection drops.
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            self.wfile.write(b"x" * 1000)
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


def test_a_download_that_fails_keeps_the_file_that_was_there(tmp_path, file_server):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"the earlier download")
    with pytest.raises(NetworkError, match="RemoteProtocolError") as caught:
        download(f"{file_server}/cut", path)
    assert caught.value.request is not None
    assert caught.value.request.url == f"{file_server}/cut"
    assert download(f"{file_server}/missing", path) is None
    assert path.read_bytes() == b"the earlier download"
    assert list(tmp_path.iterdir()) == [path]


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


def test_a_csv_without_headers_is_added_to_when_a_query_continues(tmp_path):
    def write(query, path):
        return write_csv(query, path, fields=["id", "post"], headers=False)

    assert _interrupted(tmp_path, write, "items.csv") == 4
    lines = (tmp_path / "items.csv").read_text().splitlines()
    assert lines == [f"{name},{name[:2]}" for name in EVERYTHING]


def test_a_csv_without_headers_or_fields_is_not_continued(tmp_path):
    def write(query, path):
        return write_csv(query, path, headers=False)

    with pytest.raises(ConfigurationError, match="no header row"):
        _interrupted(tmp_path, write, "items.csv")
    assert json.loads((tmp_path / "progress.json").read_text())["items"] == 2
    assert len((tmp_path / "items.csv").read_text().splitlines()) == 2


def test_a_selected_query_still_adds_to_its_file_when_it_continues(tmp_path):
    def write(query, path):
        return write_csv(query.select("id", parent="post"), path)

    assert _interrupted(tmp_path, write, "items.csv") == 4
    assert rows(tmp_path / "items.csv") == [{"id": name, "parent": name[:2]} for name in EVERYTHING]


def test_a_json_array_is_extended_when_a_query_continues(tmp_path):
    assert _interrupted(tmp_path, write_json, "items.json") == 4
    assert [item["id"] for item in json.loads((tmp_path / "items.json").read_text())] == EVERYTHING


@pytest.mark.parametrize("asynchronous", [False, True])
def test_a_csv_writer_holds_the_checkpoint_of_the_iterator_it_is_given(tmp_path, asynchronous):
    progress = tmp_path / "posts.checkpoint"
    path = tmp_path / "posts.csv"
    client, _, _ = toy(ToyServer(posts=10, page_size=5))

    async def collect(killed_after: int | None = None) -> None:
        query = client.posts().resumable(progress, every=0)
        iterator = aiter(query) if asynchronous else iter(query)
        out = CsvWriter(path, append=True, iterator=iterator)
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


def test_a_csv_writer_saves_the_checkpoint_it_holds_when_the_loop_fails(tmp_path):
    client, server, _ = toy(ToyServer(posts=3, comments=2), retry=Retry(attempts=0))
    server.broken.add("p1")
    progress = tmp_path / "progress.json"
    path = tmp_path / "items.csv"
    # From another collection, so the first run replaces it.
    path.write_text("id\nold\n")

    def copy() -> None:
        query = client.posts().comments().resumable(progress)
        iterator = iter(query)
        with CsvWriter(path, append=query.continuing, iterator=iterator) as out:
            for item in iterator:
                out.write(item)

    with pytest.raises(NotFoundError):
        copy()
    assert json.loads(progress.read_text())["items"] == 2
    server.broken.clear()
    copy()
    assert [row["id"] for row in rows(path)] == EVERYTHING
    # An iterator without a checkpoint file has nothing to hold.
    with CsvWriter(tmp_path / "plain.csv", iterator=iter(client.posts())) as out:
        out.write({"id": "x"})
    assert [row["id"] for row in rows(tmp_path / "plain.csv")] == ["x"]


# -- runs that fail ------------------------------------------------------------


def _raises(error: BaseException) -> Callable[..., NoReturn]:
    def fail(*args: object, **options: object) -> NoReturn:
        raise error

    return fail


WRITERS = [(write_jsonl, "items.jsonl"), (write_csv, "items.csv"), (write_json, "items.json")]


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

    def block(count: int) -> None:
        with writer(path, append=append) as out:
            for number in range(count):
                out.write({"id": number})
            raise RuntimeError("failed")

    with pytest.raises(RuntimeError):
        block(0)
    assert not path.exists()
    path.write_text("id\n")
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
    out = writer(path, append=True)
    out.close()
    assert path.read_text() == empty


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


# -- JSON Lines cut off in the middle ----------------------------------------------


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16"])
@pytest.mark.parametrize("before", [None, "", '{"id": 0}', '{"id": 0}\n'])
def test_an_item_that_is_written_in_part_is_taken_back(tmp_path, small_disk, encoding, before):
    path = tmp_path / "items.jsonl"
    if before is not None:
        path.write_text(before, encoding=encoding, newline="")
    old = path.read_bytes() if before is not None else b""
    out = JsonlWriter(path, append=before is not None, encoding=encoding)
    small_disk.room = 9
    with pytest.raises(OSError, match="No space left on device"):
        out.write({"id": 1})
    assert path.read_bytes() == old
    # Whoever catches the error can make some room and go on.
    small_disk.room = 1000
    out.write({"id": 2})
    small_disk.room = 5
    with pytest.raises(OSError, match="No space left on device"):
        out.write({"id": 3})
    small_disk.room = 1000
    out.close()
    lines = [before.strip()] if before else []
    assert path.read_text(encoding=encoding).splitlines() == [*lines, '{"id": 2}']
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


LAST = {
    "id": 2,
    "text": 'caf\u00e9 "\U0001f44b" \\ \x01',
    "more": [None, -1.5e-300, True, {}, [False]],
}


@pytest.mark.parametrize(
    ("encoding", "inside"),
    [
        ("utf-8", "utf-8"),
        ("utf-8", "utf-8-sig"),
        ("utf-8-sig", "utf-8-sig"),
        ("utf-16", "utf-16-le"),
        ("utf-16", "utf-16-be"),
        ("utf-16-be", "utf-16-be"),
        ("utf-32", "utf-32-be"),
        ("cp1252", "cp1252"),
    ],
)
@pytest.mark.parametrize("before", ["", '{"id": 0}\n', '{"id": 0}\n{"id": 1}\r\n'])
def test_append_drops_an_item_that_was_cut_off_anywhere(tmp_path, caplog, encoding, inside, before):
    path = tmp_path / "items.jsonl"
    mark = "\ufeff" if encoding in ("utf-16", "utf-32") else ""
    start = f"{mark}{before}".encode(inside)
    line = tools._json_text(LAST, None, encoding)
    last, newline = (
        line.encode(inside.removesuffix("-sig")),
        "\n".encode(inside.removesuffix("-sig")),
    )
    for size in range(len(last + newline)):
        path.write_bytes(start + (last + newline)[:size])
        caplog.clear()
        with JsonlWriter(path, append=True, encoding=encoding) as out:
            assert path.read_bytes() == start + (last + newline)[:size]
            out.write({"id": 3})
        kept = "" if size < len(last) else f"{line}\n"
        expected = f'{mark}{before}{kept}{{"id": 3}}\n'
        assert path.read_bytes() == expected.encode(inside), size
        dropped = size if size < len(last) else size - len(last)
        amount = "byte" if dropped == 1 else f"{dropped} bytes"
        assert caplog.messages == (
            [f"{path} ended in the middle of a line, as after a crash; dropped its last {amount}"]
            if dropped
            else []
        )


@pytest.mark.parametrize("encoding", ["utf-8-sig", "utf-16", "utf-32"])
def test_append_to_a_file_that_ends_in_its_byte_order_mark(tmp_path, encoding):
    path = tmp_path / "items.jsonl"
    whole = '{"id": 1}\n'.encode(encoding)
    for size in range(len("".encode(encoding)) + 1):
        path.write_bytes(whole[:size])
        with JsonlWriter(path, append=True, encoding=encoding) as out:
            out.write({"id": 1})
        assert path.read_bytes() == whole, size


def test_a_long_line_that_was_cut_off_is_dropped_whole(tmp_path):
    path = tmp_path / "items.jsonl"
    for encoding in ("utf-8", "utf-16-le"):
        # In UTF-16 these have the bytes of a newline between them.
        text = "\u0a0a\u0a00" * 50_000
        start = f'{{"id": "{text}"}}\n'.encode(encoding)
        path.write_bytes(start + f'{{"id": "{text}'.encode(encoding))
        with JsonlWriter(path, append=True, encoding=encoding) as out:
            out.write({"id": 1})
        assert path.read_bytes() == start + '{"id": 1}\n'.encode(encoding)


def test_an_item_that_was_cut_off_stays_until_there_is_another(tmp_path, caplog):
    client, server, _ = toy(retry=Retry(attempts=0))
    path = tmp_path / "items.jsonl"
    before = b'{"id": 1}\n{"id": 2, "te'
    path.write_bytes(before)
    server.failures.append(500)
    with pytest.raises(ApiError):
        write_jsonl(client.posts(), path, append=True)
    assert write_jsonl([], path, append=True) == 0
    assert (path.read_bytes(), caplog.messages) == (before, [])


@pytest.mark.parametrize(
    "text",
    [
        "some words",
        "Notes\n- one\n-",
        'She said:\n"hello',
        "id,text\n1,a",
        '{"id": 1}\n{"id": 2}, {"id": 3',
        '{"id": 1}\n{"id": 2, text: "a"',
        '{\n  "id": 1\n}',
        '{\n  "id": 1,\n  "te',
        '[\n  {"id": 1},\n  {"id": 2',
        '[{"id": 1}, {"id": 2',
        '{"id": 1}\n\0\0\0\0',
        '{"id": 1}\n{"text": "\udce9"}',
    ],
)
def test_append_refuses_a_file_that_ends_in_something_else(tmp_path, text):
    client, server, _ = toy()
    path = tmp_path / "items"
    before = text.encode("utf-8", "surrogateescape")
    path.write_bytes(before)
    with pytest.raises(ConfigurationError) as caught:
        write_jsonl(client.posts(), path, append=True)
    assert str(caught.value) == (
        f"{path} ends in a line that is not JSON, so no items can be added to it; "
        "correct or delete that line, or write to another file"
    )
    assert (server.paths, path.read_bytes()) == ([], before)
    # Another run can still replace it.
    assert write_jsonl(client.posts(), path) == 5


@pytest.mark.parametrize("text", ['{"id": 1}\n  ', '{"id": 1} ', '{"id": 1}\n"two"', "12"])
def test_a_last_line_that_is_whole_or_blank_stays(tmp_path, caplog, text):
    path = tmp_path / "items.jsonl"
    path.write_text(text, newline="")
    write_jsonl([{"id": 3}], path, append=True)
    assert path.read_text() == f'{text}\n{{"id": 3}}\n'
    assert caplog.messages == []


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


def test_write_json_keeps_the_earlier_file_when_writing_fails(tmp_path, temporary):
    path = tmp_path / "items.json"
    write_json([{"a": 1}], path)
    with pytest.raises(TypeError):
        write_json([{"a": 2}, {"b": object()}], path)
    assert json.loads(path.read_text()) == [{"a": 1}]
    assert [file.name for file in tmp_path.iterdir()] == ["items.json"]


def test_the_checkpoint_is_not_saved_when_the_csv_cannot_be_written(
    tmp_path, monkeypatch, temporary
):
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


def test_the_checkpoint_is_not_saved_when_the_json_cannot_be_written(
    tmp_path, monkeypatch, temporary
):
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


def _no_room(*args: object, **options: object) -> NoReturn:
    raise OSError(errno.ENOSPC, "No space left on device")


HELD = [
    (write_csv, "posts.csv", "rows", '["a", "b"]'),
    (write_json, "posts.json", "items", ["a", "b"]),
]


@pytest.mark.parametrize(("write", "name", "what", "tags"), HELD)
def test_what_cannot_be_written_is_kept_in_a_file_that_the_error_names(
    tmp_path, monkeypatch, temporary, write, name, what, tags
):
    client, server, _ = toy(ToyServer(posts=2))
    server.posts[0] |= {"title": CUT, "tags": ["a", "b"]}
    path, progress = tmp_path / name, tmp_path / "progress.json"
    query = client.posts().resumable(progress)
    path.write_text("old")
    with monkeypatch.context() as patch:
        patch.setattr(tools, "replacing", _no_room)
        with pytest.raises(OSError, match="No space left on device") as caught:
            write(query, path)
    [kept] = temporary.iterdir()
    assert (caught.value.errno, caught.value.filename) == (errno.ENOSPC, str(path))
    assert f"(the {what} collected are in {kept})" in str(caught.value)
    assert kept.suffix == ".jsonl"
    assert [json.loads(line) for line in kept.read_text().splitlines()] == [
        {"id": "p0", "title": CUT, "tags": tags},
        {"id": "p1", "title": "Post 1"},
    ]
    if os.name == "posix":
        assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert path.read_text() == "old"
    # The next run collects them again.
    assert not progress.exists()
    assert write(query, path) == 2
    assert saved_ids(path) == ["p0", "p1"]
    assert list(temporary.iterdir()) == [kept]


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


@pytest.mark.parametrize(("write", "name", "what", "tags"), HELD)
def test_the_first_error_is_raised_when_the_items_cannot_be_kept_either(
    tmp_path, monkeypatch, temporary, write, name, what, tags
):
    class Full(io.BytesIO):
        write = writelines = _no_room

    def open_full(descriptor: int, mode: str) -> Full:
        os.close(descriptor)
        return Full()

    monkeypatch.setattr(tools, "replacing", _raises(OSError(errno.EIO, "Input/output error")))
    monkeypatch.setattr(os, "fdopen", open_full)
    with pytest.raises(OSError, match="Input/output error") as caught:
        write([{"id": 1}], tmp_path / name)
    assert caught.value.errno == errno.EIO
    assert (
        f"(the {what} collected are lost, as {temporary} cannot hold them either: "
        "No space left on device)"
    ) in str(caught.value)
    assert list(temporary.iterdir()) == []


@pytest.mark.parametrize("write", [write_csv, write_json])
@pytest.mark.parametrize("stop", [KeyboardInterrupt, BrokenPipeError])
def test_a_write_that_is_stopped_has_not_failed(tmp_path, monkeypatch, temporary, write, stop):
    monkeypatch.setattr(tools, "replacing", _raises(stop()))
    with pytest.raises(stop):
        write([{"id": 1}], tmp_path / "items")
    assert list(temporary.iterdir()) == []


def test_items_that_json_cannot_hold_are_kept_as_text(tmp_path, temporary):
    day = date(2026, 12, 22)
    with pytest.raises(TypeError, match="not JSON serializable") as caught:
        write_json([{"id": 1}, {"day": day}], tmp_path / "items.json")
    [kept] = temporary.iterdir()
    assert str(kept) in caught.value.__notes__[-1]
    assert kept.read_text() == '{"id": 1}\n{"day": "2026-12-22"}\n'


@pytest.mark.parametrize("failure", [OSError(errno.ENOSPC, "No space"), KeyboardInterrupt()])
def test_rows_that_are_added_in_part_are_taken_back(tmp_path, monkeypatch, temporary, failure):
    client, server, _ = toy(ToyServer(posts=3, comments=2), retry=Retry(attempts=0))
    path = tmp_path / "items.csv"
    query = client.posts().comments().resumable(tmp_path / "progress.json")
    server.broken.add("p1")
    with pytest.raises(NotFoundError):
        write_csv(query, path)
    server.broken.clear()
    before = path.read_bytes()

    class Stops(csv.DictWriter):
        def writerows(self, rows):
            self.writerow(next(rows))
            raise failure

    with monkeypatch.context() as patch:
        patch.setattr(csv, "DictWriter", Stops)
        with pytest.raises(type(failure)):
            write_csv(query, path)
    assert path.read_bytes() == before
    kept = [saved_ids(file) for file in temporary.iterdir()]
    assert kept == ([EVERYTHING[2:]] if isinstance(failure, OSError) else [])
    assert write_csv(query, path) == 4
    assert saved_ids(path) == EVERYTHING


def test_a_full_temporary_directory_is_named_and_the_rows_before_are_written(
    tmp_path, small_temporary
):
    client, _, _ = toy()
    path, progress = tmp_path / "posts.csv", tmp_path / "progress.json"
    query = client.posts().resumable(progress)
    with pytest.raises(OSError, match="No space left on device") as caught:
        write_csv(query, path)
    assert caught.value.filename == str(small_temporary)
    assert f"the rows for {path} wait there" in str(caught.value)
    # Room for two rows and a part of the third.
    assert saved_ids(path) == ["p0", "p1"]
    assert json.loads(progress.read_text())["items"] == 2
    for ids in (["p0", "p1", "p2", "p3"], ["p0", "p1", "p2", "p3", "p4"]):
        with contextlib.suppress(OSError):
            write_csv(query, path)
        assert saved_ids(path) == ids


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
