"""The registries the console reads may be the copies their owners publish to
S3, so the box needs no other repository's checkout.

Each test drives the production read path (`drivers.context.read_document`
and `default_object_lister`) against a fake S3 client that fails as boto3
does: a missing key is `NoSuchKey`, a refusal is a `ClientError` whose message
names the account and role. A source the console cannot read must fail the way
a missing or unreadable local file does — FAILED, never an empty registry.
"""
from __future__ import annotations

import io
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from console.adapters import declared_registry, object_store, yaml_directory
from console.config import resolve_local_paths
from console.drivers import context as ctx
from console.model.envelope import AdapterStatus

BUCKET = "example-bucket"
LM = datetime(2026, 12, 1, tzinfo=timezone.utc)
#: What a real AccessDenied message carries; it must never reach a rendered line.
DENIED_MESSAGE = "User: arn:aws:sts::000000000000:assumed-role/example/x is not authorized"


class ClientError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.response = {"Error": {"Code": code, "Message": message}}


class NoSuchKey(ClientError):
    def __init__(self) -> None:
        super().__init__("NoSuchKey", "The specified key does not exist.")


class FakeS3:
    """Objects by key; `denied` keys and prefixes raise AccessDenied; listings
    come back `page_size` keys a page, as `list_objects_v2` pages them."""

    class exceptions:
        NoSuchKey = NoSuchKey
        ClientError = ClientError

    def __init__(self, page_size: int = 1000) -> None:
        self.objects: dict[str, bytes] = {}
        self.denied: set[str] = set()
        self.page_size = page_size
        self.list_calls = 0

    def _check(self, key: str) -> None:
        if any(key.startswith(d) for d in self.denied):
            raise ClientError("AccessDenied", DENIED_MESSAGE)

    def list_objects_v2(self, **kwargs: Any) -> dict[str, Any]:
        self.list_calls += 1
        prefix = kwargs.get("Prefix", "")
        self._check(prefix)
        keys = sorted(k for k in self.objects if k.startswith(prefix))
        start = int(kwargs.get("ContinuationToken") or 0)
        page = keys[start:start + self.page_size]
        more = start + self.page_size < len(keys)
        out: dict[str, Any] = {"IsTruncated": more,
                               "Contents": [{"Key": k, "LastModified": LM} for k in page]}
        if more:
            out["NextContinuationToken"] = str(start + self.page_size)
        return out

    def get_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 - boto3's spelling
        self._check(Key)
        if Key not in self.objects:
            raise NoSuchKey()
        return {"Body": io.BytesIO(self.objects[Key])}


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    fake = FakeS3()
    monkeypatch.setattr(ctx, "_boto3_available", lambda: True)
    monkeypatch.setattr(ctx, "_aws_client", lambda service, region=None: fake)
    return fake


def _row(cid: str) -> bytes:
    return f"component_id: {cid}\nowner: example\nsubstrate: lambda\n".encode()


# ------------------------------------------------------- yaml-directory ---

def test_registry_on_s3_reads_every_page_of_the_prefix(s3: FakeS3) -> None:
    s3.page_size = 2
    for n in range(5):
        s3.objects[f"ops/registry/comp-{n}.yaml"] = _row(f"comp-{n}")
    s3.objects["ops/registry.old/comp-x.yaml"] = _row("comp-x")  # a sibling prefix, not the folder
    result = yaml_directory.fetch({"path": f"s3://{BUCKET}/ops/registry"})
    assert result.status is AdapterStatus.OK, result.unavailable
    assert {e.id for e in result.entities} == {f"comp-{n}" for n in range(5)}
    assert s3.list_calls == 3
    first = next(e for e in result.entities if e.id == "comp-0")
    assert first.provenance.source == f"s3://{BUCKET}/ops/registry/comp-0.yaml"
    assert first.provenance.evidence == f"s3://{BUCKET}/ops/registry/comp-0.yaml"


def test_registry_on_s3_with_access_denied_reads_failed_not_empty(s3: FakeS3) -> None:
    s3.objects["ops/registry/comp-a.yaml"] = _row("comp-a")
    s3.denied.add("ops/registry/")
    result = yaml_directory.fetch({"path": f"s3://{BUCKET}/ops/registry/"})
    assert result.status is AdapterStatus.FAILED
    assert result.entities == ()
    assert result.unavailable == (f"s3://{BUCKET}/ops/registry: unreadable: ClientError AccessDenied",)
    assert "arn:" not in " ".join(result.unavailable)


def test_registry_on_s3_with_one_unreadable_object_serves_no_rows(s3: FakeS3) -> None:
    s3.objects["ops/registry/comp-a.yaml"] = _row("comp-a")
    s3.objects["ops/registry/comp-b.yaml"] = _row("comp-b")
    s3.denied.add("ops/registry/comp-b.yaml")
    result = yaml_directory.fetch({"path": f"s3://{BUCKET}/ops/registry/"})
    assert result.status is AdapterStatus.FAILED
    assert result.entities == ()
    assert result.unavailable == (
        f"s3://{BUCKET}/ops/registry/comp-b.yaml: unreadable: ClientError AccessDenied",)


def test_registry_on_an_empty_s3_prefix_is_failed_like_an_empty_folder(s3: FakeS3) -> None:
    result = yaml_directory.fetch({"path": f"s3://{BUCKET}/ops/registry/"})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == (f"s3://{BUCKET}/ops/registry: no component files",)


def test_registry_on_a_whole_bucket_is_refused_not_listed(s3: FakeS3) -> None:
    s3.objects["arcticdb/huge.bin"] = b"x"
    result = yaml_directory.fetch({"path": f"s3://{BUCKET}/"})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == (
        f"s3://{BUCKET}: refused: a registry folder must name a prefix, not a whole bucket",)
    assert s3.list_calls == 0


def test_registry_on_s3_with_no_room_to_stage_is_failed_not_raised(
        s3: FakeS3, monkeypatch: pytest.MonkeyPatch) -> None:
    s3.objects["ops/registry/comp-a.yaml"] = _row("comp-a")

    def no_space(*_a: object, **_k: object) -> object:
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(yaml_directory.tempfile, "TemporaryDirectory", no_space)
    result = yaml_directory.fetch({"path": f"s3://{BUCKET}/ops/registry/"})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == ("registry staging folder: unreadable: OSError",)


def test_registry_on_s3_with_malformed_yaml_is_failed_naming_the_object(s3: FakeS3) -> None:
    s3.objects["ops/registry/comp-a.yaml"] = b"component_id: [comp-a\n"
    result = yaml_directory.fetch({"path": f"s3://{BUCKET}/ops/registry/"})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable[0].startswith(f"s3://{BUCKET}/ops/registry/comp-a.yaml: unreadable: ")


def test_registry_on_s3_with_a_nested_key_is_refused_like_a_subfolder(s3: FakeS3) -> None:
    s3.objects["ops/registry/comp-a.yaml"] = _row("comp-a")
    s3.objects["ops/registry/old/comp-b.yaml"] = _row("comp-b")
    result = yaml_directory.fetch({"path": f"s3://{BUCKET}/ops/registry/"})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == (f"s3://{BUCKET}/ops/registry/old: not a component file",)


def test_registry_on_s3_and_a_local_folder_refuse_one_id_declared_in_both(
        s3: FakeS3, tmp_path: Path) -> None:
    s3.objects["ops/registry/comp-a.yaml"] = _row("comp-a")
    _ = (tmp_path / "comp-a.yaml").write_bytes(_row("comp-a"))
    result = yaml_directory.fetch({"path": [str(tmp_path), f"s3://{BUCKET}/ops/registry/"]})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == (
        f"s3://{BUCKET}/ops/registry/comp-a.yaml: its component_id or an alias is also "
        f"declared by {tmp_path}/comp-a.yaml",)


def test_registry_on_s3_without_the_aws_extra_is_failed_not_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ctx, "_boto3_available", lambda: False)
    result = yaml_directory.fetch({"path": f"s3://{BUCKET}/ops/registry/"})
    assert result.status is AdapterStatus.FAILED
    assert result.unavailable == (
        f"s3://{BUCKET}/ops/registry: unreadable: an s3:// registry needs the `aws` extra",)


def test_relative_path_resolution_keeps_a_registry_s3_uri(tmp_path: Path) -> None:
    config: dict[str, object] = {
        "registry": {"adapter": "yaml-directory", "path": [f"s3://{BUCKET}/ops/registry/", "local.d"]},
        "adapters": [{"name": "a", "kind": "declared-registry",
                      "config": {"path": f"s3://{BUCKET}/ARTIFACT_REGISTRY.yaml", "kind": "artifact"}}],
    }
    resolved = resolve_local_paths(config, str(tmp_path))
    assert resolved["registry"]["path"] == [f"s3://{BUCKET}/ops/registry/", str(tmp_path / "local.d")]  # pyright: ignore[reportIndexIssue]
    assert resolved["adapters"][0]["config"]["path"] == f"s3://{BUCKET}/ARTIFACT_REGISTRY.yaml"  # pyright: ignore[reportIndexIssue]


# ---------------------------------------------- declared-registry / keys_from ---

_ARTIFACTS = b"artifacts:\n  - key: data/a.json\n    cadence: 1h\n  - key: data/b.json\n    cadence: 1h\n"
_URI = f"s3://{BUCKET}/_freshness_monitor/ARTIFACT_REGISTRY.yaml"


def _declared(path: str) -> Any:
    return declared_registry.fetch({"path": path, "kind": "artifact", "id_field": "key",
                                    "entries_field": "artifacts"})


def test_artifact_registry_on_s3_reads_its_rows(s3: FakeS3) -> None:
    s3.objects["_freshness_monitor/ARTIFACT_REGISTRY.yaml"] = _ARTIFACTS
    result = _declared(_URI)
    assert result.status is AdapterStatus.OK
    assert {e.id for e in result.entities} == {"data/a.json", "data/b.json"}
    assert result.entities[0].provenance.evidence == _URI


def test_artifact_registry_missing_on_s3_is_failed_as_a_missing_file_is(s3: FakeS3, tmp_path: Path) -> None:
    on_s3 = _declared(_URI)
    on_disk = _declared(str(tmp_path / "ARTIFACT_REGISTRY.yaml"))
    assert on_s3.status is on_disk.status is AdapterStatus.FAILED
    assert on_s3.unavailable == on_disk.unavailable == ("all",)


def test_artifact_registry_access_denied_on_s3_is_failed_not_empty(s3: FakeS3) -> None:
    s3.objects["_freshness_monitor/ARTIFACT_REGISTRY.yaml"] = _ARTIFACTS
    s3.denied.add("_freshness_monitor/")
    result = _declared(_URI)
    assert result.status is AdapterStatus.FAILED
    assert result.entities == ()
    assert result.unavailable == ("source",)


def _observed(stat: dict[str, str | None]) -> Any:
    return object_store.fetch(
        {"bucket": BUCKET, "keys_from": {"path": _URI, "entries_field": "artifacts", "id_field": "key"}},
        stat=lambda uri: stat.get(uri),
        now=datetime(2026, 12, 1, 0, 30, tzinfo=timezone.utc),
    )


def test_keys_from_an_s3_registry_heads_each_declared_key(s3: FakeS3) -> None:
    s3.objects["_freshness_monitor/ARTIFACT_REGISTRY.yaml"] = _ARTIFACTS
    result = _observed({f"s3://{BUCKET}/data/a.json": LM.isoformat()})
    assert result.status is AdapterStatus.OK
    assert {e.id for e in result.entities} == {"data/a.json", "data/b.json"}


def test_keys_from_an_unreadable_s3_registry_is_failed_not_empty(s3: FakeS3) -> None:
    s3.objects["_freshness_monitor/ARTIFACT_REGISTRY.yaml"] = _ARTIFACTS
    s3.denied.add("_freshness_monitor/")
    result = _observed({})
    assert result.status is AdapterStatus.FAILED
    assert result.entities == ()
    assert result.unavailable == ("keys_from",)
