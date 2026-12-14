"""Security regression tests for object-store bounds and schema input validation."""

from pathlib import Path

import pytest
from taparash.connectors.cloud import (
    GCSObjectStore,
    LocalObjectStore,
    ObjectInfo,
    load_from_storage,
)
from taparash.schema_validation import RecordSchema, SchemaError, parse_json_records


class _MemoryStore:
    def __init__(self, payload: bytes, reported_size: int = 1) -> None:
        self.payload = payload
        self.reported_size = reported_size

    def list_objects(self, prefix: str = ""):
        yield ObjectInfo("data.txt", self.reported_size)

    def read_object(self, key: str, max_bytes: int) -> bytes:
        return self.payload


class _FakeBlob:
    name = "data.txt"
    size = 1

    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.requested_range = None

    def download_as_bytes(self, *, start: int, end: int) -> bytes:
        self.requested_range = (start, end)
        return self.payload[start : end + 1]


class _FakeBucket:
    def __init__(self, blob: _FakeBlob) -> None:
        self.blob = blob

    def get_blob(self, key: str):
        return self.blob


class _FakeGCSClient:
    def __init__(self, blob: _FakeBlob) -> None:
        self._bucket = _FakeBucket(blob)

    def bucket(self, name: str):
        return self._bucket


def test_local_store_rejects_path_traversal(tmp_path: Path) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("do not read", encoding="utf-8")
    store = LocalObjectStore(root)

    with pytest.raises(PermissionError, match="escapes"):
        store.read_object("../secret.txt", max_bytes=100)


def test_local_store_enforces_actual_read_limit(tmp_path: Path) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    (root / "large.txt").write_bytes(b"0123456789")
    store = LocalObjectStore(root)

    with pytest.raises(ValueError, match="byte limit"):
        store.read_object("large.txt", max_bytes=5)


def test_load_from_storage_rechecks_actual_payload_against_object_limit() -> None:
    store = _MemoryStore(b"payload exceeds limit")

    result = load_from_storage(
        "s3://example/data/",
        store=store,
        max_object_bytes=5,
    )

    assert result.chunks == []
    assert result.objects_read == 0
    assert result.skipped[0]["reason"].startswith("ValueError:")


def test_load_from_storage_enforces_total_budget_using_downloaded_bytes() -> None:
    store = _MemoryStore(b"1234567890")

    result = load_from_storage(
        "s3://example/data/",
        store=store,
        max_object_bytes=20,
        max_total_bytes=5,
    )

    assert result.chunks == []
    assert result.objects_read == 0
    assert result.bytes_read == 0
    assert result.skipped == [{"key": "data.txt", "reason": "total byte budget reached"}]


def test_gcs_read_bounds_transfer_even_if_metadata_is_stale() -> None:
    blob = _FakeBlob(b"0123456789")
    store = GCSObjectStore("bucket", client=_FakeGCSClient(blob))

    with pytest.raises(ValueError, match="byte limit"):
        store.read_object("data.txt", max_bytes=5)

    assert blob.requested_range == (0, 5)


def test_schema_rejects_nested_unbounded_regex_quantifiers() -> None:
    with pytest.raises(SchemaError, match="nested unbounded quantifiers"):
        RecordSchema.from_dict({"fields": {"value": {"type": "string", "pattern": "(a+)+$"}}})


def test_storage_listing_work_is_limited_even_when_objects_are_unsupported() -> None:
    class _ManyObjectsStore:
        def __init__(self) -> None:
            self.yielded = 0

        def list_objects(self, prefix: str = ""):
            for index in range(20):
                self.yielded += 1
                yield ObjectInfo(f"unsupported-{index}.bin", 1)

        def read_object(self, key: str, max_bytes: int) -> bytes:
            raise AssertionError("unsupported objects must not be read")

    store = _ManyObjectsStore()
    result = load_from_storage("s3://example/data/", store=store, max_objects=3)

    assert store.yielded == 3
    assert result.objects_read == 0
    assert len(result.skipped) == 3
    assert all(entry["reason"] == "unsupported file type" for entry in result.skipped)


def test_storage_listing_work_is_limited_when_reads_fail(monkeypatch) -> None:
    class _FailingStore:
        def __init__(self) -> None:
            self.yielded = 0

        def list_objects(self, prefix: str = ""):
            for index in range(20):
                self.yielded += 1
                yield ObjectInfo(f"data-{index}.txt", 7)

        def read_object(self, key: str, max_bytes: int) -> bytes:
            raise OSError("read failed")

    store = _FailingStore()
    result = load_from_storage("s3://example/data/", store=store, max_objects=3)

    assert store.yielded == 3
    assert result.objects_read == 0
    assert len(result.skipped) == 3


def test_pdf_parser_passes_record_limit_to_incremental_pdf_reader(monkeypatch) -> None:
    from taparash.connectors import formats

    observed = {}

    def fake_load_pdf(path, **kwargs):
        observed.update(kwargs)
        return []

    monkeypatch.setattr(formats, "MAX_DOCUMENT_BYTES", 1024)
    monkeypatch.setattr("taparash.connectors.pdf.load_pdf", fake_load_pdf, raising=False)
    try:
        import fitz  # noqa: F401
    except ImportError:
        pytest.skip("PyMuPDF is not installed")

    result = formats.parse_document_bytes("sample.pdf", b"%PDF-test", max_records=7)
    assert result.chunks == []
    assert observed["max_chunks"] == 7


def test_pdf_chunker_rejects_before_accumulating_over_limit(monkeypatch, tmp_path: Path) -> None:
    from taparash.connectors import pdf

    class FakePage:
        def get_text(self, kind):
            return "x" * 80

    class FakeDocument(list):
        def close(self):
            pass

    import types

    fake_doc = FakeDocument([FakePage(), FakePage()])
    monkeypatch.setattr(pdf, "_PYMUPDF", True)
    monkeypatch.setattr(
        pdf,
        "fitz",
        types.SimpleNamespace(open=lambda _path: fake_doc, Rect=lambda bbox: bbox),
        raising=False,
    )
    monkeypatch.setattr(pdf, "_median_font_size", lambda _page: 12.0)

    monkeypatch.setattr(
        FakePage,
        "get_text",
        lambda self, kind: {
            "blocks": [
                {
                    "type": 0,
                    "bbox": (0, 0, 10, 10),
                    "lines": [{"spans": [{"text": "x" * 80, "size": 10}]}],
                },
                {
                    "type": 0,
                    "bbox": (0, 0, 10, 10),
                    "lines": [{"spans": [{"text": "y" * 80, "size": 10}]}],
                },
            ]
        },
    )
    monkeypatch.setattr(FakePage, "find_tables", lambda self: None, raising=False)

    source = tmp_path / "sample.pdf"
    source.write_bytes(b"%PDF-test")
    with pytest.raises(ValueError, match="maximum of 1 chunks"):
        pdf.load_pdf(source, min_chunk_chars=1, max_chunks=1)


def test_json_record_parser_rejects_record_count_over_limit() -> None:
    with pytest.raises(ValueError, match="maximum of 1 records"):
        parse_json_records('[{"text":"first"},{"text":"second"}]', max_rows=1)


def test_json_record_parser_incrementally_rejects_large_array() -> None:
    class GuardedContent(str):
        def __getitem__(self, key):
            if isinstance(key, slice) and key.start == 0 and key.stop is None:
                raise AssertionError("parser attempted to copy the full input")
            return super().__getitem__(key)

    with pytest.raises(ValueError, match="maximum of 1 records"):
        parse_json_records(GuardedContent('[{"text":"first"},{"text":"second"}]'), max_rows=1)


def test_load_from_storage_enforces_hard_limits_and_positive_values() -> None:
    store = _MemoryStore(b"{}")
    with pytest.raises(ValueError, match="positive integer"):
        load_from_storage("s3://example/data/", store=store, max_objects=0)
    with pytest.raises(ValueError, match="hard limit"):
        load_from_storage("s3://example/data/", store=store, max_object_bytes=50 * 1024 * 1024 + 1)


def test_storage_load_handles_unexpected_parser_exceptions_safely(monkeypatch) -> None:
    from taparash.connectors import cloud

    class _BrokenParserStore(_MemoryStore):
        def list_objects(self, prefix: str = ""):
            yield ObjectInfo("data.txt", 7)

    def broken_parser(*args, **kwargs):
        raise RuntimeError("parser included sensitive details")

    monkeypatch.setattr(cloud, "parse_document_bytes", broken_parser)
    result = load_from_storage("s3://example/data/", store=_BrokenParserStore(b"payload"))

    assert result.objects_read == 0
    assert result.chunks == []
    assert result.skipped == [
        {"key": "data.txt", "reason": "RuntimeError: object could not be read or parsed"}
    ]
