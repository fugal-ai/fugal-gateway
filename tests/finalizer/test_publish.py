"""Stores, upload order, crash recovery and immutability."""

from __future__ import annotations

import datetime as dt
import hashlib
import logging

import httpx
import pytest

from fugal_gateway.finalizer.artifact import FINALIZED, MANIFEST, UPLOAD_ORDER
from fugal_gateway.finalizer.publish import (
    ALREADY_PUBLISHED,
    PUBLISHED,
    ImmutableArtifactError,
    LocalDirPublisher,
    PublishError,
    S3Publisher,
    publish_epoch,
    read_finalized,
    sigv4_authorization,
)

from .helpers import BOB, Crash, RecordingPublisher, journal_row
from .test_artifact import build

EPOCH_ID = "e00000010"
KEYS = [f"inference/v1/{EPOCH_ID}/{name}" for name in UPLOAD_ORDER]


@pytest.fixture
def files(signer):
    return dict(build(signer, [journal_row(earn_pico=3_000), journal_row(hotkey=BOB)]).files)


@pytest.fixture
def other_files(signer):
    return dict(build(signer, [journal_row(earn_pico=4_000)]).files)


@pytest.fixture
def store(tmp_path):
    return RecordingPublisher(tmp_path / "store")


# ------------------------------------------------------------------- publish_epoch


def test_files_go_up_in_order_with_finalized_last(store, files):
    assert read_finalized(store, EPOCH_ID) is None
    assert publish_epoch(store, EPOCH_ID, files) == PUBLISHED
    assert store.puts == KEYS
    assert store.puts[-1].endswith("/_FINALIZED")
    assert store.stored(EPOCH_ID) == files
    assert read_finalized(store, EPOCH_ID) == hashlib.sha256(files[MANIFEST]).hexdigest().encode()
    # On disk, at the documented path.
    assert (store.root / "inference" / "v1" / EPOCH_ID / "aggregated.jsonl").read_bytes() == (
        files["aggregated.jsonl"]
    )


def test_publishing_the_same_bytes_again_is_a_noop(store, files):
    publish_epoch(store, EPOCH_ID, files)
    assert publish_epoch(store, EPOCH_ID, files) == ALREADY_PUBLISHED
    assert publish_epoch(store, EPOCH_ID, dict(files)) == ALREADY_PUBLISHED
    assert store.puts == KEYS  # nothing was written a second time


@pytest.mark.parametrize("name", UPLOAD_ORDER)
def test_different_bytes_for_a_finalized_epoch_are_refused_loudly(store, files, name, caplog):
    publish_epoch(store, EPOCH_ID, files)
    before = store.stored(EPOCH_ID)
    caplog.set_level(logging.ERROR)
    with pytest.raises(ImmutableArtifactError, match="immutable"):
        publish_epoch(store, EPOCH_ID, {**files, name: files[name] + b"x"})
    assert "REFUSED" in caplog.text and EPOCH_ID in caplog.text
    assert store.stored(EPOCH_ID) == before and store.puts == KEYS


def test_a_whole_different_artifact_for_a_finalized_epoch_is_refused(store, files, other_files):
    publish_epoch(store, EPOCH_ID, files)
    with pytest.raises(ImmutableArtifactError):
        publish_epoch(store, EPOCH_ID, other_files)
    assert store.stored(EPOCH_ID) == files


@pytest.mark.parametrize("crash_at", range(5))
def test_a_crash_before_any_file_is_recovered_by_running_again(store, files, crash_at):
    store.crash_at = crash_at  # dies instead of writing file number `crash_at`
    with pytest.raises(Crash):
        publish_epoch(store, EPOCH_ID, files)
    # Whatever is there, the epoch is NOT published: no marker.
    assert read_finalized(store, EPOCH_ID) is None
    assert store.puts == KEYS[:crash_at]

    store.crash_at = None
    assert publish_epoch(store, EPOCH_ID, files) == PUBLISHED
    assert store.stored(EPOCH_ID) == files
    assert store.puts == KEYS  # only the missing files were written; _FINALIZED last
    assert store.puts[-1].endswith("/_FINALIZED")


def test_a_crash_right_after_finalized_is_seen_as_published(store, files):
    store.crash_after = 4
    with pytest.raises(Crash):
        publish_epoch(store, EPOCH_ID, files)
    store.crash_after = None
    assert publish_epoch(store, EPOCH_ID, files) == ALREADY_PUBLISHED
    assert store.puts == KEYS


@pytest.mark.parametrize("fail_at", range(5))
def test_a_storage_error_midway_is_recovered_by_running_again(store, files, fail_at):
    class FailOnce(RecordingPublisher):
        def put(self, key, data):
            if len(self.puts) == fail_at and not getattr(self, "failed", False):
                self.failed = True
                raise PublishError("store down")
            super().put(key, data)

    s = FailOnce(store.root)
    with pytest.raises(PublishError):
        publish_epoch(s, EPOCH_ID, files)
    assert read_finalized(s, EPOCH_ID) is None
    assert publish_epoch(s, EPOCH_ID, files) == PUBLISHED
    assert s.stored(EPOCH_ID) == files and s.puts == KEYS


def test_leftovers_of_an_unfinished_attempt_are_replaced(store, files, other_files, caplog):
    # An attempt with other bytes died before the marker: nothing was published.
    store.crash_at = 3
    with pytest.raises(Crash):
        publish_epoch(store, EPOCH_ID, other_files)
    store.crash_at = None
    caplog.set_level(logging.WARNING)
    assert publish_epoch(store, EPOCH_ID, files) == PUBLISHED
    assert store.stored(EPOCH_ID) == files
    assert "unfinished attempt" in caplog.text


def test_publish_wants_exactly_the_five_files(store, files):
    with pytest.raises(PublishError):
        publish_epoch(store, EPOCH_ID, {k: v for k, v in files.items() if k != FINALIZED})
    with pytest.raises(PublishError):
        publish_epoch(store, EPOCH_ID, {**files, "extra": b""})
    assert store.puts == []


# --------------------------------------------------------------- LocalDirPublisher


def test_local_put_is_atomic_and_leaves_no_temporary_files(tmp_path):
    pub = LocalDirPublisher(tmp_path)
    pub.put("inference/v1/e1/a.json", b"one")
    pub.put("inference/v1/e1/a.json", b"two")  # not finalized: may be replaced
    assert pub.get("inference/v1/e1/a.json") == b"two"
    assert pub.get("inference/v1/e1/missing") is None
    assert [p.name for p in (tmp_path / "inference/v1/e1").iterdir()] == ["a.json"]


def test_local_directory_refuses_changes_once_finalized(tmp_path):
    pub = LocalDirPublisher(tmp_path)
    pub.put("inference/v1/e1/a.json", b"one")
    pub.put("inference/v1/e1/_FINALIZED", b"hash")
    pub.put("inference/v1/e1/a.json", b"one")  # the same bytes: fine
    with pytest.raises(ImmutableArtifactError):
        pub.put("inference/v1/e1/a.json", b"two")
    with pytest.raises(ImmutableArtifactError):
        pub.put("inference/v1/e1/new.json", b"x")
    with pytest.raises(ImmutableArtifactError):
        pub.put("inference/v1/e1/_FINALIZED", b"other")
    assert pub.get("inference/v1/e1/a.json") == b"one"


@pytest.mark.parametrize("key", ["", "/abs", "a/../b", "a//b", "a/./b", "..", "a\\b", "a/"])
def test_keys_cannot_leave_the_root(tmp_path, key):
    pub = LocalDirPublisher(tmp_path / "root")
    with pytest.raises(PublishError):
        pub.put(key, b"x")
    with pytest.raises(PublishError):
        pub.get(key)


def test_local_errors_are_publish_errors(tmp_path):
    (tmp_path / "file").write_bytes(b"")
    pub = LocalDirPublisher(tmp_path / "file")  # the root is a file: nothing can be written
    with pytest.raises(PublishError):
        pub.put("a/b", b"x")
    with pytest.raises(PublishError):
        pub.put("a", "text")  # type: ignore[arg-type]


# ------------------------------------------------------------------------------ S3

# The worked examples in the Amazon S3 API reference ("Signature Calculations for the
# Authorization Header: Transferring Payload in a Single Chunk"). The credentials are the
# documentation's examples, not anyone's keys.
DOC_AKID = "AKIAIOSFODNN7EXAMPLE"
DOC_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def doc_sign(method, path, headers, payload, query=None):
    return sigv4_authorization(
        method,
        path=path,
        query=query,
        headers={
            "Host": "examplebucket.s3.amazonaws.com",
            "x-amz-date": "20130524T000000Z",
            **headers,
        },
        payload_sha256=payload,
        access_key_id=DOC_AKID,
        secret_access_key=DOC_SECRET,
        region="us-east-1",
    )


def test_sigv4_matches_the_s3_reference_get_object_example():
    auth = doc_sign(
        "GET", "/test.txt", {"Range": "bytes=0-9", "x-amz-content-sha256": EMPTY}, EMPTY
    )
    assert auth == (
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20130524/us-east-1/s3/aws4_request, "
        "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
        "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"
    )


def test_sigv4_matches_the_s3_reference_put_object_example():
    payload = hashlib.sha256(b"Welcome to Amazon S3.").hexdigest()
    assert payload == "44ce7dd67c959e0d3524ffac1771dfbba87d2b6b4b4e99e42034a8b803f8b072"
    auth = doc_sign(
        "PUT",
        "/test$file.text",  # the "$" must be percent-encoded in the canonical path
        {
            "Date": "Fri, 24 May 2013 00:00:00 GMT",
            "x-amz-storage-class": "REDUCED_REDUNDANCY",
            "x-amz-content-sha256": payload,
        },
        payload,
    )
    assert auth.endswith(
        "SignedHeaders=date;host;x-amz-content-sha256;x-amz-date;x-amz-storage-class, "
        "Signature=98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd"
    )


def test_sigv4_matches_the_s3_reference_list_objects_example():
    auth = doc_sign(
        "GET", "/", {"x-amz-content-sha256": EMPTY}, EMPTY, query={"max-keys": "2", "prefix": "J"}
    )
    assert auth.endswith(
        "Signature=34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"
    )


S3_SECRET = "test-secret-not-a-real-credential"


class FakeS3:
    """An in-memory bucket behind httpx.MockTransport that checks every signature the way
    S3 would: recomputed from the request as it arrived on the wire."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.requests: list[httpx.Request] = []
        self.status: int | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status is not None:
            return httpx.Response(self.status, content=b"<Error><Code>Nope</Code></Error>")
        body = request.content
        assert request.headers["x-amz-content-sha256"] == hashlib.sha256(body).hexdigest()
        path = request.url.path  # decoded
        assert request.url.raw_path.decode() == path  # our keys need no escaping
        expected = sigv4_authorization(
            request.method,
            path=path,
            headers={
                "host": request.headers["host"],
                "x-amz-content-sha256": request.headers["x-amz-content-sha256"],
                "x-amz-date": request.headers["x-amz-date"],
            },
            payload_sha256=hashlib.sha256(body).hexdigest(),
            access_key_id="test-access-key-id",
            secret_access_key=S3_SECRET,
            region="auto",
        )
        if request.headers["authorization"] != expected:
            return httpx.Response(403)
        if request.method == "PUT":
            self.objects[path] = body
            return httpx.Response(200)
        if path in self.objects:
            return httpx.Response(200, content=self.objects[path])
        return httpx.Response(404)


def s3(fake: FakeS3, **over) -> S3Publisher:
    args = dict(
        endpoint="https://objects.example.test",
        bucket="fugal-artifacts",
        region="auto",
        access_key_id="test-access-key-id",
        secret_access_key=S3_SECRET,
        client=httpx.Client(transport=httpx.MockTransport(fake)),
        now=lambda: dt.datetime(2026, 11, 26, 12, 0, 0, tzinfo=dt.UTC),
    )
    args.update(over)
    return S3Publisher(**args)


def test_s3_publishes_an_epoch_with_signed_requests(files):
    fake = FakeS3()
    pub = s3(fake)
    assert pub.get(KEYS[0]) is None
    assert publish_epoch(pub, EPOCH_ID, files) == PUBLISHED
    assert fake.objects == {
        f"/fugal-artifacts/inference/v1/{EPOCH_ID}/{name}": files[name] for name in UPLOAD_ORDER
    }
    puts = [r.url.path for r in fake.requests if r.method == "PUT"]
    assert puts[-1].endswith("/_FINALIZED") and len(puts) == 5
    assert all(r.headers["x-amz-date"] == "20261126T120000Z" for r in fake.requests)
    assert publish_epoch(pub, EPOCH_ID, files) == ALREADY_PUBLISHED
    with pytest.raises(ImmutableArtifactError):
        publish_epoch(pub, EPOCH_ID, {**files, MANIFEST: files[MANIFEST] + b" "})


def test_s3_key_prefix_and_endpoint_path(files):
    fake = FakeS3()
    pub = s3(fake, endpoint="https://objects.example.test/base/", key_prefix="mainnet/")
    pub.put("inference/v1/e1/x", b"data")
    assert list(fake.objects) == ["/base/fugal-artifacts/mainnet/inference/v1/e1/x"]
    assert pub.get("inference/v1/e1/x") == b"data"


def test_s3_a_wrong_secret_is_rejected_by_the_store():
    fake = FakeS3()
    pub = s3(fake, secret_access_key="another-secret")
    with pytest.raises(PublishError, match="HTTP 403"):
        pub.put("inference/v1/e1/x", b"data")
    assert fake.objects == {}


@pytest.mark.parametrize("status", [500, 503, 403, 301])
def test_s3_errors_are_publish_errors_without_bodies_or_secrets(status, caplog):
    fake = FakeS3()
    fake.status = status
    pub = s3(fake)
    caplog.set_level(logging.DEBUG)
    for call in (lambda: pub.get("a/b"), lambda: pub.put("a/b", b"x")):
        with pytest.raises(PublishError) as err:
            call()
        assert f"HTTP {status}" in str(err.value)
        assert "Nope" not in str(err.value) and S3_SECRET not in str(err.value)
    assert S3_SECRET not in caplog.text + repr(pub)
    assert "test-access-key-id" not in repr(pub)


def test_s3_a_transport_failure_is_a_publish_error():
    def boom(request):
        raise httpx.ConnectError("no route to objects.example.test")

    pub = s3(FakeS3(), client=httpx.Client(transport=httpx.MockTransport(boom)))
    with pytest.raises(PublishError, match="ConnectError") as err:
        pub.get("a/b")
    assert err.value.__cause__ is None  # the transport's message is not carried along


@pytest.mark.parametrize(
    "over",
    [
        {"endpoint": "ftp://x"},
        {"endpoint": "not a url"},
        {"bucket": ""},
        {"bucket": "a/b"},
        {"secret_access_key": ""},
        {"access_key_id": ""},
        {"key_prefix": "no-slash"},
    ],
)
def test_s3_refuses_a_bad_configuration(over):
    with pytest.raises(PublishError):
        s3(FakeS3(), **over)
