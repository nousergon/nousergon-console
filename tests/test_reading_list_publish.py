"""``reading-list --publish`` against a fake S3 client that fails the way S3 does.

The fake answers ``get_object`` for a missing key with botocore's ``NoSuchKey``
ClientError, a denied key with ``AccessDenied``, and can fail one
``put_object``, so the console's own S3 reader and writer run unchanged.
"""

from __future__ import annotations

import copy
import io
import json
import pathlib
from typing import Any

import pytest
import yaml
from botocore.exceptions import ClientError

from console import aws
from console.__main__ import main
from console.jobs.reading_list import collect, publish

FIXTURES = pathlib.Path(__file__).parent / "reading_list_fixtures"
CASE = json.loads((FIXTURES / "parity_case.json").read_text())
FEED = (FIXTURES / "feed_rss.xml").read_bytes()
BUCKET, PREFIX, TICKS = "test-bucket", "lists/reading/", "ticks/reads.json"
IDENTITY = {"name": "reading-list", "title": "Reading list", "console_url": "https://console.example/page",
            "edit_url_base": "https://git.example/edit/", "sources_file": "lists/sources.yaml",
            "prefix": PREFIX, "done_store": TICKS}


class FakeS3:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects, self.denied, self.fail_put, self.puts = dict(objects), set[str](), set[str](), list[str]()

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        if Key in self.denied:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "secret detail"}}, "GetObject")
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Key])}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:  # noqa: N803
        if Key in self.fail_put:
            raise ClientError({"Error": {"Code": "SlowDown", "Message": "secret detail"}}, "PutObject")
        self.objects[Key] = Body
        self.puts.append(Key)


class _Env:
    def bucket(self, role: str) -> str:
        assert role == publish.BUCKET_ROLE
        return BUCKET


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path) -> FakeS3:
    fake = FakeS3({f"{PREFIX}state.json": json.dumps(CASE["state"]).encode(),
                   TICKS: json.dumps({"marks": {k: {"done": True} for k in CASE["done"]}}).encode()})
    monkeypatch.setattr(aws, "client", lambda service, region=None: fake)
    monkeypatch.setattr(publish.env, "resolve", lambda: _Env())
    monkeypatch.setattr(collect, "http_get", lambda url: FEED if url.endswith("/rss") else b'{"hits": []}')
    return fake


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr("nousergon_lib.run_check.emit", lambda envelope, bucket: seen.append(envelope) or "s3://ok")
    return seen


def _publish(tmp_path: pathlib.Path, identity: dict[str, str] | None = IDENTITY, **extra: Any) -> int:
    cfg = {**copy.deepcopy(CASE["config"]), **extra,
           "sources": [{"id": "blog", "type": "feed", "name": "Blog", "url": "https://feeds.example/rss"}]}
    cfg.pop("list", None)
    if identity is not None:
        cfg["list"] = identity
    (tmp_path / "list.yaml").write_text(yaml.safe_dump(cfg))
    return main(["reading-list", "--config", str(tmp_path / "list.yaml"), "--week", CASE["week"], "--publish",
                 "--cadence-minutes", "10080", "--grace-minutes", "1440"])


def test_missing_stored_state_is_an_error_not_a_fresh_backlog(tmp_path: pathlib.Path, s3: FakeS3,
                                                              records: list[dict[str, Any]]) -> None:
    del s3.objects[f"{PREFIX}state.json"]
    assert _publish(tmp_path) == 1
    assert s3.puts == [] and records[-1]["status"] == "error"


@pytest.mark.parametrize(("identity", "extra"), [(None, {}), ({**IDENTITY, "console_url": ""}, {}),
                                                 (IDENTITY, {"focus": {"slots": 5}})])
def test_a_list_without_its_identity_is_refused_before_reading(tmp_path: pathlib.Path, s3: FakeS3,
                                                               records: list[dict[str, Any]],
                                                               identity: dict[str, str] | None,
                                                               extra: dict[str, Any]) -> None:
    assert _publish(tmp_path, identity, **extra) == 2
    assert s3.puts == [] and records == []


def test_a_failed_write_leaves_the_week_unpublished_so_the_rerun_writes_it(
        tmp_path: pathlib.Path, s3: FakeS3, records: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]) -> None:
    before = s3.objects[f"{PREFIX}state.json"]
    s3.fail_put.add(f"{PREFIX}index.json")
    assert _publish(tmp_path) == 1
    assert s3.objects[f"{PREFIX}state.json"] == before and records[-1]["status"] == "error"
    printed = capsys.readouterr()
    assert "secret detail" not in printed.out + printed.err + json.dumps(records)

    s3.fail_put.clear()
    assert _publish(tmp_path) == 0
    assert s3.puts[-3:] == [f"{PREFIX}week-{CASE['week']}.md", f"{PREFIX}index.json", f"{PREFIX}state.json"]
    assert CASE["week"] in [w["week"] for w in json.loads(s3.objects[f"{PREFIX}state.json"])["weeks"]]
    assert records[-1]["status"] == "ok"

    writes = len(s3.puts)
    assert _publish(tmp_path) == 0  # the backstop run: already published, nothing written
    assert len(s3.puts) == writes and records[-1]["status"] == "ok"


def test_an_unreadable_tick_store_is_unknown_not_ok(tmp_path: pathlib.Path, s3: FakeS3,
                                                    records: list[dict[str, Any]]) -> None:
    s3.denied.add(TICKS)
    assert _publish(tmp_path) == 1
    index = json.loads(s3.objects[f"{PREFIX}index.json"])
    assert index["summary"]["marked_done"] == "unknown"
    assert records[-1]["status"] == "error"
    assert [f["key"] for f in records[-1]["findings"]] == ["ticks"]
