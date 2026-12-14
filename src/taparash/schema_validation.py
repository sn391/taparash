"""Dependency-free JSON / CSV record schema validation.

Validate structured records *before* they enter the quality pipeline so that
malformed rows are reported (``SCHEMA_INVALID``) instead of being silently
filtered or crashing downstream stages.

Schema format (a small, explicit subset - not full JSON Schema)::

    {
      "fields": {
        "id":     {"type": "integer", "required": true, "minimum": 1},
        "text":   {"type": "string",  "required": true, "min_length": 20, "max_length": 5000},
        "lang":   {"type": "string",  "enum": ["en", "de", "fr"]},
        "source": {"type": "string",  "pattern": "^https?://"},
        "score":  {"type": "number",  "minimum": 0, "maximum": 1}
      },
      "allow_extra": true
    }

Supported field types: ``string``, ``integer``, ``number``, ``boolean``.
For CSV input every cell arrives as a string, so values are coerced to the
declared type first (empty cells count as missing).
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

SCHEMA_REASON_CODE = "SCHEMA_INVALID"

_TYPES = ("string", "integer", "number", "boolean")
_FIELD_KEYS = {
    "type", "required", "min_length", "max_length", "pattern",
    "enum", "minimum", "maximum",
}
_MAX_PATTERN_LENGTH = 256
_MAX_ERRORS_PER_RECORD = 20
_MAX_REGEX_INPUT = 10_000
# Nested/adjacent unbounded quantifiers such as "(a+)+" or "(.*)*" backtrack
# catastrophically; schemas can come from API clients, so refuse them outright.
_CATASTROPHIC_RE = re.compile(r"\([^()]*[+*][^()]*\)\s*(?:[+*]|\{\d+,\d*\})")


class SchemaError(ValueError):
    """Raised when a schema definition itself is invalid."""


@dataclass
class FieldSpec:
    name: str
    type: str = "string"
    required: bool = False
    min_length: Optional[int] = None
    max_length: Optional[int] = None
    pattern: Optional[str] = None
    enum: Optional[List[Any]] = None
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    _regex: Optional["re.Pattern[str]"] = field(default=None, repr=False, compare=False)


@dataclass
class RecordResult:
    """Validation outcome for one record."""

    index: int
    valid: bool
    errors: List[str] = field(default_factory=list)
    record: Dict[str, Any] = field(default_factory=dict)


class RecordSchema:
    """A validated set of field constraints."""

    def __init__(self, fields: Dict[str, FieldSpec], allow_extra: bool = True) -> None:
        if not fields:
            raise SchemaError("A schema needs at least one field.")
        self.fields = fields
        self.allow_extra = allow_extra

    # -- construction ---------------------------------------------------

    @classmethod
    def from_dict(cls, definition: Dict[str, Any]) -> "RecordSchema":
        if not isinstance(definition, dict) or not isinstance(definition.get("fields"), dict):
            raise SchemaError("Schema must be an object with a 'fields' object.")
        unknown_top = set(definition) - {"fields", "allow_extra"}
        if unknown_top:
            raise SchemaError(f"Unknown schema key(s): {', '.join(sorted(unknown_top))}")
        specs: Dict[str, FieldSpec] = {}
        for name, raw in definition["fields"].items():
            if not isinstance(raw, dict):
                raise SchemaError(f"Field {name!r} must be an object.")
            unknown = set(raw) - _FIELD_KEYS
            if unknown:
                raise SchemaError(f"Field {name!r}: unknown key(s) {', '.join(sorted(unknown))}")
            ftype = raw.get("type", "string")
            if ftype not in _TYPES:
                raise SchemaError(f"Field {name!r}: type must be one of {_TYPES}.")
            spec = FieldSpec(
                name=name,
                type=ftype,
                required=bool(raw.get("required", False)),
                min_length=raw.get("min_length"),
                max_length=raw.get("max_length"),
                pattern=raw.get("pattern"),
                enum=raw.get("enum"),
                minimum=raw.get("minimum"),
                maximum=raw.get("maximum"),
            )
            _check_spec(spec)
            specs[name] = spec
        return cls(specs, allow_extra=bool(definition.get("allow_extra", True)))

    @classmethod
    def from_json(cls, text: str) -> "RecordSchema":
        try:
            return cls.from_dict(json.loads(text))
        except json.JSONDecodeError as exc:
            raise SchemaError(f"Schema is not valid JSON: {exc}") from exc

    # -- validation -----------------------------------------------------

    def validate_record(self, record: Any, index: int = 0, coerce: bool = False) -> RecordResult:
        """Validate one mapping.  ``coerce=True`` converts string cells (CSV)."""
        if not isinstance(record, dict):
            return RecordResult(index, False, ["record must be an object"], {})
        errors: List[str] = []
        cleaned: Dict[str, Any] = dict(record)
        for name, spec in self.fields.items():
            value = record.get(name)
            missing = name not in record or value is None or (coerce and value == "")
            if missing:
                if spec.required:
                    errors.append(f"{name}: required field is missing")
                continue
            if coerce and isinstance(value, str) and spec.type != "string":
                value, coerce_error = _coerce(value, spec.type)
                if coerce_error:
                    errors.append(f"{name}: {coerce_error}")
                    continue
                cleaned[name] = value
            errors.extend(_check_value(spec, value))
            if len(errors) >= _MAX_ERRORS_PER_RECORD:
                errors.append("further errors omitted")
                break
        if not self.allow_extra:
            extras = sorted(set(record) - set(self.fields))
            if extras:
                errors.append(f"unexpected field(s): {', '.join(extras)}")
        return RecordResult(index, not errors, errors, cleaned)

    def validate_records(
        self, records: Iterable[Any], coerce: bool = False
    ) -> Iterator[RecordResult]:
        for index, record in enumerate(records):
            yield self.validate_record(record, index=index, coerce=coerce)


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_csv(content: str, max_rows: Optional[int] = None) -> List[Dict[str, str]]:
    """Parse CSV text with a header row into a list of dicts."""
    reader = csv.DictReader(io.StringIO(content))
    if not reader.fieldnames:
        raise ValueError("CSV input has no header row.")
    rows: List[Dict[str, str]] = []
    for row in reader:
        rows.append({k: (v if v is not None else "") for k, v in row.items() if k is not None})
        if max_rows is not None and len(rows) > max_rows:
            raise ValueError(f"CSV input exceeds the maximum of {max_rows} rows.")
    return rows


def parse_json_records(content: str, max_rows: Optional[int] = None) -> List[Any]:
    """Parse a JSON array or JSON-lines document, enforcing row limits while decoding."""
    stripped = content.strip()
    if not stripped:
        return []
    records: List[Any] = []
    if stripped.startswith("["):
        decoder = json.JSONDecoder()
        position = 1
        while True:
            while position < len(stripped) and stripped[position].isspace():
                position += 1
            if position < len(stripped) and stripped[position] == "]":
                if records and stripped[position - 1] == ",":
                    raise ValueError("Invalid JSON array: trailing comma.")
                position += 1
                if stripped[position:].strip():
                    raise ValueError("Invalid JSON array: trailing content.")
                return records
            try:
                record, position = decoder.raw_decode(stripped, position)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON array: {exc}") from exc
            records.append(record)
            if max_rows is not None and len(records) > max_rows:
                raise ValueError(f"Input exceeds the maximum of {max_rows} records.")
            while position < len(stripped) and stripped[position].isspace():
                position += 1
            if position >= len(stripped):
                raise ValueError("Invalid JSON array: expected ',' or ']'.")
            if stripped[position] == ",":
                position += 1
                continue
            if stripped[position] == "]":
                position += 1
                if stripped[position:].strip():
                    raise ValueError("Invalid JSON array: trailing content.")
                return records
            raise ValueError("Invalid JSON array: expected ',' or ']'.")

    for lineno, line in enumerate(stripped.splitlines(), 1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON on line {lineno}: {exc}") from exc
        if max_rows is not None and len(records) > max_rows:
            raise ValueError(f"Input exceeds the maximum of {max_rows} records.")
    return records


def summarize(results: List[RecordResult]) -> Dict[str, Any]:
    """Aggregate per-record results into a compact report."""
    invalid = [r for r in results if not r.valid]
    return {
        "total": len(results),
        "valid": len(results) - len(invalid),
        "invalid": len(invalid),
        "errors": [{"index": r.index, "errors": r.errors} for r in invalid],
    }


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------

def _check_spec(spec: FieldSpec) -> None:
    for key in ("min_length", "max_length"):
        val = getattr(spec, key)
        if val is not None and (not isinstance(val, int) or isinstance(val, bool) or val < 0):
            raise SchemaError(f"Field {spec.name!r}: {key} must be a non-negative integer.")
    if (
        spec.min_length is not None
        and spec.max_length is not None
        and spec.min_length > spec.max_length
    ):
        raise SchemaError(f"Field {spec.name!r}: min_length exceeds max_length.")
    for key in ("minimum", "maximum"):
        val = getattr(spec, key)
        if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float))):
            raise SchemaError(f"Field {spec.name!r}: {key} must be a number.")
    if spec.minimum is not None and spec.maximum is not None and spec.minimum > spec.maximum:
        raise SchemaError(f"Field {spec.name!r}: minimum exceeds maximum.")
    if spec.enum is not None and (not isinstance(spec.enum, list) or not spec.enum):
        raise SchemaError(f"Field {spec.name!r}: enum must be a non-empty list.")
    if spec.pattern is not None:
        if not isinstance(spec.pattern, str) or len(spec.pattern) > _MAX_PATTERN_LENGTH:
            raise SchemaError(
                f"Field {spec.name!r}: pattern must be a string of at most "
                f"{_MAX_PATTERN_LENGTH} characters."
            )
        if _CATASTROPHIC_RE.search(spec.pattern):
            raise SchemaError(
                f"Field {spec.name!r}: pattern uses nested unbounded quantifiers "
                "(risk of catastrophic backtracking)."
            )
        try:
            spec._regex = re.compile(spec.pattern)
        except re.error as exc:
            raise SchemaError(f"Field {spec.name!r}: invalid pattern ({exc}).") from exc
    if spec.type != "string" and (
        spec.min_length is not None or spec.max_length is not None or spec.pattern is not None
    ):
        raise SchemaError(
            f"Field {spec.name!r}: min_length/max_length/pattern apply to strings only."
        )
    if spec.type in ("string", "boolean") and (
        spec.minimum is not None or spec.maximum is not None
    ):
        raise SchemaError(f"Field {spec.name!r}: minimum/maximum apply to numbers only.")


def _coerce(value: str, ftype: str) -> Tuple[Any, Optional[str]]:
    text = value.strip()
    if ftype == "integer":
        try:
            return int(text), None
        except ValueError:
            return value, f"{value!r} is not an integer"
    if ftype == "number":
        try:
            number = float(text)
        except ValueError:
            return value, f"{value!r} is not a number"
        if number != number or number in (float("inf"), float("-inf")):
            return value, f"{value!r} is not a finite number"
        return number, None
    if ftype == "boolean":
        lowered = text.lower()
        if lowered in ("true", "1", "yes"):
            return True, None
        if lowered in ("false", "0", "no"):
            return False, None
        return value, f"{value!r} is not a boolean"
    return value, None


def _check_value(spec: FieldSpec, value: Any) -> List[str]:
    errors: List[str] = []
    name = spec.name
    if spec.type == "string":
        if not isinstance(value, str):
            return [f"{name}: expected string, got {type(value).__name__}"]
        if spec.min_length is not None and len(value) < spec.min_length:
            errors.append(f"{name}: length {len(value)} < min_length {spec.min_length}")
        if spec.max_length is not None and len(value) > spec.max_length:
            errors.append(f"{name}: length {len(value)} > max_length {spec.max_length}")
        if spec._regex is not None:
            if len(value) > _MAX_REGEX_INPUT:
                errors.append(f"{name}: too long to pattern-match (> {_MAX_REGEX_INPUT} characters)")
            elif not spec._regex.search(value):
                errors.append(f"{name}: does not match pattern {spec.pattern!r}")
    elif spec.type == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return [f"{name}: expected integer, got {type(value).__name__}"]
    elif spec.type == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return [f"{name}: expected number, got {type(value).__name__}"]
    elif spec.type == "boolean":
        if not isinstance(value, bool):
            return [f"{name}: expected boolean, got {type(value).__name__}"]
    if spec.type in ("integer", "number"):
        if spec.minimum is not None and value < spec.minimum:
            errors.append(f"{name}: {value} < minimum {spec.minimum}")
        if spec.maximum is not None and value > spec.maximum:
            errors.append(f"{name}: {value} > maximum {spec.maximum}")
    if spec.enum is not None and value not in spec.enum:
        errors.append(f"{name}: {value!r} is not one of the allowed values")
    return errors
