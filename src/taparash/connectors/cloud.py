"""Cloud and local object-storage connectors.

Load documents straight from object storage into pipeline-ready chunks::

    from taparash.connectors.cloud import load_from_storage

    result = load_from_storage("s3://my-bucket/exports/2025/")
    batch = TaparashFilter().process_batch(result.chunks)

Supported URI schemes
---------------------
``s3://bucket/prefix``            Amazon S3 (``pip install boto3``)
``gs://bucket/prefix``            Google Cloud Storage (``pip install google-cloud-storage``)
``az://container/prefix``         Azure Blob Storage (``pip install azure-storage-blob``;
                                  uses ``AZURE_STORAGE_CONNECTION_STRING``)
``file:///path``                  Local directory (only inside ``allowed_local_roots``)

Credentials come from each SDK's normal discovery chain; nothing is stored by
Taparash.  Every read is bounded (object count, per-object and total bytes)
so a prefix containing unexpectedly large data cannot exhaust memory.  The
SDK clients are injectable (``client=``) which keeps the connectors unit-testable
and lets you supply custom endpoints, retries, or credentials.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from ..config import DocumentChunk
from ..schema_validation import RecordSchema
from .formats import is_supported, parse_document_bytes

CLOUD_SCHEMES = ("s3", "gs", "az")
SUPPORTED_SCHEMES = CLOUD_SCHEMES + ("file",)

DEFAULT_MAX_OBJECTS = 1000
DEFAULT_MAX_OBJECT_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_TOTAL_BYTES = 500 * 1024 * 1024
HARD_MAX_TOTAL_BYTES = 500 * 1024 * 1024
HARD_MAX_OBJECTS = 1000
HARD_MAX_RECORDS_PER_OBJECT = 100_000


@dataclass(frozen=True)
class ObjectInfo:
    key: str
    size: int


@dataclass(frozen=True)
class StorageLocation:
    scheme: str
    bucket: str
    prefix: str


@dataclass
class StorageLoadResult:
    """Everything produced by one :func:`load_from_storage` call."""

    chunks: List[DocumentChunk] = field(default_factory=list)
    schema_errors: List[Dict[str, Any]] = field(default_factory=list)
    objects_read: int = 0
    bytes_read: int = 0
    skipped: List[Dict[str, str]] = field(default_factory=list)


def parse_storage_uri(uri: str) -> StorageLocation:
    """Split a storage URI into scheme, bucket/container and key prefix."""
    parsed = urlparse(uri)
    scheme = parsed.scheme.lower()
    if scheme == "azure":
        scheme = "az"
    if scheme not in SUPPORTED_SCHEMES:
        raise ValueError(
            f"Unsupported storage URI {uri!r}. Use one of: "
            + ", ".join(f"{s}://" for s in SUPPORTED_SCHEMES)
        )
    if scheme == "file":
        path = url2pathname(unquote(parsed.path))
        if parsed.netloc and parsed.netloc != "localhost":
            path = f"//{parsed.netloc}{path}"
        if not path:
            raise ValueError("file:// URI needs a path.")
        return StorageLocation("file", "", path)
    if not parsed.netloc:
        raise ValueError(f"Storage URI {uri!r} is missing a bucket/container name.")
    return StorageLocation(scheme, parsed.netloc, unquote(parsed.path).lstrip("/"))


# ---------------------------------------------------------------------------
# Object stores
# ---------------------------------------------------------------------------


class ObjectStore:
    """Minimal read-only object-store interface."""

    def list_objects(self, prefix: str = "") -> Iterator[ObjectInfo]:  # pragma: no cover
        raise NotImplementedError

    def read_object(self, key: str, max_bytes: int) -> bytes:  # pragma: no cover
        raise NotImplementedError


class LocalObjectStore(ObjectStore):
    """Directory-backed store that can never read outside ``root``."""

    def __init__(self, root: "str | Path") -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise ValueError(f"Local storage root is not a directory: {self.root}")

    def _resolve(self, key: str) -> Path:
        candidate = (self.root / key.lstrip("/\\")).resolve()
        if candidate != self.root and not candidate.is_relative_to(self.root):
            raise PermissionError("Path escapes the storage root.")
        return candidate

    def list_objects(self, prefix: str = "") -> Iterator[ObjectInfo]:
        base = self._resolve(prefix)
        if base.is_file():
            yield ObjectInfo(base.relative_to(self.root).as_posix(), base.stat().st_size)
            return
        if not base.is_dir():
            return
        for path in sorted(base.rglob("*")):
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved.is_file() and resolved.is_relative_to(self.root):
                yield ObjectInfo(path.relative_to(self.root).as_posix(), resolved.stat().st_size)

    def read_object(self, key: str, max_bytes: int) -> bytes:
        path = self._resolve(key)
        if path.stat().st_size > max_bytes:
            raise ValueError(f"Object {key!r} exceeds the {max_bytes}-byte limit.")
        with path.open("rb") as source:
            data = source.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Object {key!r} exceeds the {max_bytes}-byte limit.")
        return data


class S3ObjectStore(ObjectStore):
    """Amazon S3 (or any S3-compatible endpoint via ``client=``)."""

    def __init__(self, bucket: str, client: Any = None, **client_kwargs: Any) -> None:
        self.bucket = bucket
        if client is None:
            try:
                import boto3
            except ImportError as exc:
                raise ImportError("S3 support requires: pip install boto3") from exc
            client = boto3.client("s3", **client_kwargs)
        self.client = client

    def list_objects(self, prefix: str = "") -> Iterator[ObjectInfo]:
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for obj in page.get("Contents", []):
                if not obj["Key"].endswith("/"):
                    yield ObjectInfo(obj["Key"], int(obj.get("Size", 0)))

    def read_object(self, key: str, max_bytes: int) -> bytes:
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        data = response["Body"].read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Object {key!r} exceeds the {max_bytes}-byte limit.")
        return bytes(data)


class GCSObjectStore(ObjectStore):
    """Google Cloud Storage."""

    def __init__(self, bucket: str, client: Any = None, **client_kwargs: Any) -> None:
        if client is None:
            try:
                from google.cloud import storage
            except ImportError as exc:
                raise ImportError("GCS support requires: pip install google-cloud-storage") from exc
            client = storage.Client(**client_kwargs)
        self.bucket = client.bucket(bucket)
        self.client = client
        self.bucket_name = bucket

    def list_objects(self, prefix: str = "") -> Iterator[ObjectInfo]:
        for blob in self.client.list_blobs(self.bucket_name, prefix=prefix):
            if not blob.name.endswith("/"):
                yield ObjectInfo(blob.name, int(blob.size or 0))

    def read_object(self, key: str, max_bytes: int) -> bytes:
        blob = self.bucket.get_blob(key)
        if blob is None:
            raise FileNotFoundError(key)
        if int(blob.size or 0) > max_bytes:
            raise ValueError(f"Object {key!r} exceeds the {max_bytes}-byte limit.")
        # Request at most one byte beyond the limit so stale or forged object
        # metadata cannot make the SDK download an unbounded payload.
        data = blob.download_as_bytes(start=0, end=max_bytes)
        if len(data) > max_bytes:
            raise ValueError(f"Object {key!r} exceeds the {max_bytes}-byte limit.")
        return bytes(data)


class AzureBlobObjectStore(ObjectStore):
    """Azure Blob Storage; ``client`` is an ``azure.storage.blob.ContainerClient``."""

    def __init__(self, container: str, client: Any = None) -> None:
        if client is None:
            try:
                from azure.storage.blob import BlobServiceClient
            except ImportError as exc:
                raise ImportError("Azure support requires: pip install azure-storage-blob") from exc
            conn = os.environ.get("AZURE_STORAGE_CONNECTION_STRING")
            if not conn:
                raise ValueError("Set AZURE_STORAGE_CONNECTION_STRING for Azure Blob access.")
            client = BlobServiceClient.from_connection_string(conn).get_container_client(container)
        self.client = client

    def list_objects(self, prefix: str = "") -> Iterator[ObjectInfo]:
        for blob in self.client.list_blobs(name_starts_with=prefix or None):
            if not blob.name.endswith("/"):
                yield ObjectInfo(blob.name, int(blob.size or 0))

    def read_object(self, key: str, max_bytes: int) -> bytes:
        blob_client = self.client.get_blob_client(key)
        props = blob_client.get_blob_properties()
        if int(props.size or 0) > max_bytes:
            raise ValueError(f"Object {key!r} exceeds the {max_bytes}-byte limit.")
        # Bound the actual transfer too; stored size can be stale or untrusted.
        data = blob_client.download_blob().read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError(f"Object {key!r} exceeds the {max_bytes}-byte limit.")
        return bytes(data)


def open_store(
    location: StorageLocation,
    *,
    client: Any = None,
    allowed_local_roots: Optional[Sequence["str | Path"]] = None,
) -> "tuple[ObjectStore, str]":
    """Return ``(store, key_prefix)`` for a parsed location."""
    if location.scheme == "s3":
        return S3ObjectStore(location.bucket, client=client), location.prefix
    if location.scheme == "gs":
        return GCSObjectStore(location.bucket, client=client), location.prefix
    if location.scheme == "az":
        return AzureBlobObjectStore(location.bucket, client=client), location.prefix
    # file://
    if not allowed_local_roots:
        raise PermissionError(
            "Local file ingestion is disabled; configure allowed local roots to enable it."
        )
    target = Path(location.prefix).resolve()
    for root in allowed_local_roots:
        root_path = Path(root).resolve()
        if target == root_path or target.is_relative_to(root_path):
            store = LocalObjectStore(root_path)
            relative = "" if target == root_path else target.relative_to(root_path).as_posix()
            return store, relative
    raise PermissionError("Requested path is outside the allowed local roots.")


def load_from_storage(
    uri: str,
    *,
    store: Optional[ObjectStore] = None,
    client: Any = None,
    allowed_local_roots: Optional[Sequence["str | Path"]] = None,
    text_field: str = "text",
    schema: Optional[RecordSchema] = None,
    max_objects: int = DEFAULT_MAX_OBJECTS,
    max_object_bytes: int = DEFAULT_MAX_OBJECT_BYTES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    max_records_per_object: int = 100_000,
) -> StorageLoadResult:
    """Download and parse supported objects within explicit resource bounds.

    Unsupported or unreadable objects are recorded in ``result.skipped`` rather
    than aborting the whole load. Exceeding the object, byte, or record budgets
    is rejected. These bounds include data returned by injected ``ObjectStore``
    implementations, which may not enforce ``max_bytes`` themselves.
    """
    limits = {
        "max_objects": max_objects,
        "max_object_bytes": max_object_bytes,
        "max_total_bytes": max_total_bytes,
        "max_records_per_object": max_records_per_object,
    }
    for name, value in limits.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"{name} must be a positive integer.")
    hard_limits = {
        "max_objects": HARD_MAX_OBJECTS,
        "max_object_bytes": DEFAULT_MAX_OBJECT_BYTES,
        "max_total_bytes": HARD_MAX_TOTAL_BYTES,
        "max_records_per_object": HARD_MAX_RECORDS_PER_OBJECT,
    }
    for name, hard_limit in hard_limits.items():
        if limits[name] > hard_limit:
            raise ValueError(f"{name} cannot exceed the hard limit of {hard_limit}.")

    location = parse_storage_uri(uri)
    if store is not None:
        prefix = location.prefix if location.scheme != "file" else ""
    else:
        store, prefix = open_store(location, client=client, allowed_local_roots=allowed_local_roots)

    result = StorageLoadResult()
    for info in islice(store.list_objects(prefix), max_objects):
        if not is_supported(info.key):
            result.skipped.append({"key": info.key, "reason": "unsupported file type"})
            continue
        if info.size > max_object_bytes:
            result.skipped.append({"key": info.key, "reason": "object exceeds size limit"})
            continue
        if result.bytes_read + info.size > max_total_bytes:
            result.skipped.append({"key": info.key, "reason": "total byte budget reached"})
            break
        try:
            # Pass the remaining aggregate budget as the store read limit so the
            # implementation never needs to download more than this load can use.
            remaining_bytes = max_total_bytes - result.bytes_read
            data = store.read_object(info.key, min(max_object_bytes, remaining_bytes))
            if len(data) > max_object_bytes:
                raise ValueError(f"Object {info.key!r} exceeds the {max_object_bytes}-byte limit.")
            if len(data) > remaining_bytes:
                result.skipped.append({"key": info.key, "reason": "total byte budget reached"})
                break
            parsed = parse_document_bytes(
                info.key,
                data,
                text_field=text_field,
                schema=schema,
                max_records=max_records_per_object,
            )
        except Exception as exc:
            # Third-party parsers and SDKs can raise implementation-specific
            # errors for hostile or corrupt documents. Do not let those abort
            # ingestion, and don't echo exception text that may contain data.
            result.skipped.append(
                {
                    "key": info.key,
                    "reason": f"{type(exc).__name__}: object could not be read or parsed",
                }
            )
            continue
        result.objects_read += 1
        result.bytes_read += len(data)
        for chunk in parsed.chunks:
            chunk.metadata["source_file"] = (
                f"{location.scheme}://{location.bucket}/{info.key}"
                if location.scheme != "file"
                else info.key
            )
            result.chunks.append(chunk)
        for err in parsed.schema_errors:
            result.schema_errors.append({"key": info.key, **err})
    return result
