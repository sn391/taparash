"""Parse uploaded or downloaded document bytes into pipeline-ready chunks.

One shared implementation backs file uploads, ingestion jobs and the
cloud-storage connectors, so every entry point supports the same formats and
applies the same limits:

========================  =====================================================
Suffix                    Handling
========================  =====================================================
.txt .text .md .markdown  One chunk per blank-line separated paragraph
.rst
.jsonl .ndjson .json      One chunk per record; text taken from ``text_field``
.csv                      One chunk per row; text taken from ``text_field``
.html .htm                ``load_html`` (needs ``taparash[connectors]``)
.pdf                      ``load_pdf`` (needs ``taparash[connectors]``)
========================  =====================================================

Record formats can be validated against a
:class:`~taparash.schema_validation.RecordSchema` first; rows that fail are
reported in ``ParseResult.schema_errors`` and never reach the pipeline.
"""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Dict, List, Optional

from ..config import DocumentChunk
from ..schema_validation import (
    RecordSchema,
    parse_csv,
    parse_json_records,
)

TEXT_SUFFIXES = frozenset({".txt", ".text", ".md", ".markdown", ".rst"})
RECORD_SUFFIXES = frozenset({".jsonl", ".ndjson", ".json", ".csv"})
DOCUMENT_SUFFIXES = frozenset({".pdf", ".html", ".htm"})
SUPPORTED_SUFFIXES = TEXT_SUFFIXES | RECORD_SUFFIXES | DOCUMENT_SUFFIXES

_PARAGRAPH_SPLIT = re.compile(r"\n\s*\n")
MAX_DOCUMENT_BYTES = 50 * 1024 * 1024


@dataclass
class ParseResult:
    """Chunks extracted from one document plus any rows rejected by the schema."""

    chunks: List[DocumentChunk] = field(default_factory=list)
    schema_errors: List[Dict[str, Any]] = field(default_factory=list)


def safe_basename(name: str) -> str:
    """Return only the final path component, safe for metadata and logs."""
    base = PureWindowsPath(PurePosixPath(name or "").name).name
    cleaned = re.sub(r"[^\w.\- ]", "_", base)[:255]
    return cleaned or "unnamed"


def suffix_of(name: str) -> str:
    return os.path.splitext(name or "")[1].lower()


def is_supported(name: str) -> bool:
    return suffix_of(name) in SUPPORTED_SUFFIXES


def _decode(data: bytes) -> str:
    return data.decode("utf-8-sig", errors="replace")


def parse_document_bytes(
    filename: str,
    data: bytes,
    *,
    text_field: str = "text",
    schema: Optional[RecordSchema] = None,
    max_records: int = 100_000,
) -> ParseResult:
    """Convert raw file bytes into :class:`DocumentChunk` objects.

    Raises:
        ValueError: unsupported suffix, malformed content or ``max_records`` exceeded.
        ImportError: PDF/HTML parsing requested without ``taparash[connectors]``.
    """
    if not isinstance(data, bytes):
        raise TypeError("document data must be bytes")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError(f"Document exceeds the {MAX_DOCUMENT_BYTES}-byte parsing limit.")
    if not isinstance(max_records, int) or isinstance(max_records, bool) or max_records < 1:
        raise ValueError("max_records must be a positive integer.")
    suffix = suffix_of(filename)
    base = safe_basename(filename)
    if suffix in TEXT_SUFFIXES:
        return _parse_text(base, _decode(data), max_records)
    if suffix in RECORD_SUFFIXES:
        return _parse_records(base, suffix, _decode(data), text_field, schema, max_records)
    if suffix in (".html", ".htm"):
        return _parse_html(base, _decode(data), max_records)
    if suffix == ".pdf":
        return _parse_pdf(base, data, max_records)
    raise ValueError(
        f"Unsupported file type {suffix or '(none)'!r}. Supported: "
        f"{', '.join(sorted(SUPPORTED_SUFFIXES))}"
    )


def _parse_text(name: str, content: str, max_records: int) -> ParseResult:
    chunks = []
    for index, paragraph in enumerate(
        p.strip() for p in _PARAGRAPH_SPLIT.split(content) if p.strip()
    ):
        if index >= max_records:
            raise ValueError(f"Input exceeds the maximum of {max_records} chunks.")
        chunks.append(
            DocumentChunk(
                text=paragraph,
                metadata={"source_file": name, "format": "text", "chunk_index": index},
            )
        )
    return ParseResult(chunks=chunks)


def _parse_records(
    name: str,
    suffix: str,
    content: str,
    text_field: str,
    schema: Optional[RecordSchema],
    max_records: int,
) -> ParseResult:
    is_csv = suffix == ".csv"
    records = (
        parse_csv(content, max_rows=max_records)
        if is_csv
        else parse_json_records(content, max_rows=max_records)
    )
    result = ParseResult()
    fmt = "csv" if is_csv else "json"
    for index, record in enumerate(records):
        errors: List[str] = []
        cleaned = record
        if schema is not None:
            outcome = schema.validate_record(record, index=index, coerce=is_csv)
            errors = outcome.errors
            cleaned = outcome.record
        text = cleaned.get(text_field) if isinstance(cleaned, dict) else None
        if not errors and isinstance(record, str):
            text = record
        if not errors and not isinstance(text, str):
            errors = [f"{text_field}: missing or not a string"]
        if errors:
            result.schema_errors.append({"index": index, "errors": errors})
            continue
        result.chunks.append(
            DocumentChunk(
                text=text,
                metadata={"source_file": name, "format": fmt, "record_index": index},
            )
        )
    return result


def _parse_html(name: str, content: str, max_records: int) -> ParseResult:
    try:
        from taparash.connectors.html import load_html
    except ImportError as exc:  # pragma: no cover
        raise ImportError("HTML parsing requires: pip install taparash[connectors]") from exc
    stripped = content.lstrip()
    # load_html treats strings that do not start with "<" as file paths; never
    # allow that here (it would read arbitrary server-side files).
    if not stripped.startswith("<"):
        raise ValueError("HTML document must start with '<'.")
    chunks = load_html(stripped, source_url=name)
    if len(chunks) > max_records:
        raise ValueError(f"Input exceeds the maximum of {max_records} chunks.")
    for chunk in chunks:
        chunk.metadata["source_file"] = name
    return ParseResult(chunks=chunks)


def _parse_pdf(name: str, data: bytes, max_records: int) -> ParseResult:
    try:
        from taparash.connectors.pdf import load_pdf
    except ImportError as exc:  # pragma: no cover
        raise ImportError("PDF parsing requires: pip install taparash[connectors]") from exc
    handle, tmp_path = tempfile.mkstemp(suffix=".pdf", prefix="taparash-")
    try:
        with os.fdopen(handle, "wb") as fh:
            fh.write(data)
        chunks = load_pdf(tmp_path, max_chunks=max_records)
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    if len(chunks) > max_records:
        raise ValueError(f"Input exceeds the maximum of {max_records} chunks.")
    for chunk in chunks:
        chunk.metadata["source_file"] = name
    return ParseResult(chunks=chunks)
