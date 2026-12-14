"""Taparash command-line interface.

Entry point: taparash <command> [options]

Commands
--------
filter   Filter text chunks through the quality pipeline.
check    Evaluate a file or directory as a CI/CD quality gate.
mask     Apply PII masking only (no dedup / entropy / length checks).
version  Print version and exit.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sys
from pathlib import Path
from typing import IO, Iterator, Tuple

MAX_CLI_FILE_BYTES = 10 * 1024 * 1024
MAX_CLI_TOTAL_BYTES = 100 * 1024 * 1024
MAX_CLI_LINE_BYTES = 1024 * 1024
MAX_CLI_FILES = 1000
MAX_CLI_ENTRIES = 100_000
MAX_CLI_CHUNKS = 100_000


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="taparash",
        description="Zero-LLM data quality & compliance gateway for RAG systems.",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")
    sub.required = True

    # ---- filter ------------------------------------------------------------
    flt = sub.add_parser(
        "filter",
        help="Filter text chunks through the full quality pipeline.",
        description=(
            "Read chunks from INPUT (.jsonl or .txt), run them through all active "
            "quality gates, and write accepted chunks to OUTPUT (stdout by default). "
            "Rejected chunks are silently dropped unless --rejected is given."
        ),
    )
    flt.add_argument(
        "input",
        metavar="INPUT",
        help="Input file (.jsonl or .txt). Use '-' for stdin.",
    )
    flt.add_argument(
        "output",
        metavar="OUTPUT",
        nargs="?",
        default="-",
        help="Output file. Use '-' for stdout (default).",
    )

    # Config file
    flt.add_argument(
        "--config",
        metavar="FILE",
        help="Path to a .yaml/.yml or .toml config file. Overrides profile values; CLI flags take precedence.",
    )
    flt.add_argument(
        "--profile",
        metavar="NAME",
        help="Start with a built-in policy profile: gdpr-rag, healthcare, or strict-enterprise.",
    )

    # Format
    flt.add_argument(
        "--format",
        choices=["jsonl", "txt", "auto"],
        default="auto",
        metavar="FMT",
        help="Input format: jsonl | txt | auto (default: auto-detect from extension).",
    )
    flt.add_argument(
        "--text-field",
        default="text",
        metavar="FIELD",
        help="JSON key containing the chunk text (default: text).",
    )

    # Length
    flt.add_argument(
        "--min-length",
        type=int,
        default=None,
        metavar="N",
        help="Minimum chunk length in characters.",
    )
    flt.add_argument(
        "--max-length",
        type=int,
        default=None,
        metavar="N",
        help="Maximum chunk length in characters.",
    )

    # Gate toggles
    flt.add_argument("--no-pii", action="store_true", help="Disable PII masking.")
    flt.add_argument(
        "--no-dedup", action="store_true", help="Disable all deduplication (exact + fuzzy)."
    )
    flt.add_argument(
        "--no-fuzzy", action="store_true", help="Disable fuzzy (MinHash) deduplication only."
    )
    flt.add_argument(
        "--no-entropy", action="store_true", help="Disable entropy / gibberish filter."
    )

    # European PII opt-ins
    flt.add_argument(
        "--pii-iban",
        action="store_true",
        help="Enable IBAN detection (European bank accounts, mod-97 validated).",
    )
    flt.add_argument(
        "--pii-eu-vat",
        action="store_true",
        help="Enable EU VAT number detection (all 27 member states + UK).",
    )
    flt.add_argument(
        "--pii-eu-phone",
        action="store_true",
        help="Enable European local phone number detection (UK/FR/DE formats).",
    )

    # Output / audit
    flt.add_argument(
        "--rejected",
        metavar="FILE",
        help="Write rejected chunks to this .jsonl file (includes rejection reason).",
    )
    flt.add_argument("--no-dlq", action="store_true", help="Disable the SQLite dead-letter queue.")
    flt.add_argument(
        "--stats", action="store_true", help="Print summary statistics to stderr after processing."
    )

    # ---- check -------------------------------------------------------------
    chk = sub.add_parser(
        "check",
        help="Evaluate a file or directory as a CI/CD quality gate.",
        description=(
            "Scan text, Markdown, reStructuredText, or JSONL input without writing "
            "filtered output. Exit non-zero when a selected fail condition is found."
        ),
    )
    chk.add_argument("input", metavar="INPUT", help="Input file or directory to check.")
    chk.add_argument("--config", metavar="FILE", help="Optional YAML or TOML config file.")
    chk.add_argument("--profile", metavar="NAME", help="Optional built-in policy profile.")
    chk.add_argument(
        "--text-field",
        default="text",
        metavar="FIELD",
        help="JSON key containing the text (default: text).",
    )
    chk.add_argument(
        "--fail-on",
        action="append",
        choices=["pii-hit", "rejected"],
        default=[],
        metavar="CONDITION",
        help="Fail when PII is masked or a chunk is rejected; may be repeated.",
    )
    chk.add_argument(
        "--min-score",
        type=float,
        metavar="0-100",
        help="Fail if any chunk's explainable quality score is below this value.",
    )
    chk.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Print a machine-readable JSON summary.",
    )
    chk.add_argument("--no-pii", action="store_true", help="Disable PII masking.")
    chk.add_argument("--no-dedup", action="store_true", help="Disable exact and fuzzy dedup.")
    chk.add_argument("--no-fuzzy", action="store_true", help="Disable fuzzy deduplication.")
    chk.add_argument("--no-entropy", action="store_true", help="Disable entropy filtering.")
    chk.add_argument(
        "--min-length",
        type=int,
        default=None,
        metavar="N",
        help="Override minimum chunk length in characters.",
    )
    chk.add_argument(
        "--max-length",
        type=int,
        default=None,
        metavar="N",
        help="Override maximum chunk length in characters.",
    )

    # ---- mask --------------------------------------------------------------
    msk = sub.add_parser(
        "mask",
        help="Apply PII masking only (no other quality gates).",
        description=(
            "Read chunks from INPUT and write PII-masked text to OUTPUT. "
            "No deduplication, entropy, or length filtering is applied."
        ),
    )
    msk.add_argument(
        "input", metavar="INPUT", help="Input file (.jsonl or .txt). Use '-' for stdin."
    )
    msk.add_argument(
        "output",
        metavar="OUTPUT",
        nargs="?",
        default="-",
        help="Output file. Use '-' for stdout (default).",
    )
    msk.add_argument(
        "--format",
        choices=["jsonl", "txt", "auto"],
        default="auto",
        metavar="FMT",
        help="Input format (default: auto).",
    )
    msk.add_argument(
        "--text-field",
        default="text",
        metavar="FIELD",
        help="JSON key containing the chunk text (default: text).",
    )
    msk.add_argument("--pii-iban", action="store_true", help="Enable IBAN detection.")
    msk.add_argument("--pii-eu-vat", action="store_true", help="Enable EU VAT detection.")
    msk.add_argument("--pii-eu-phone", action="store_true", help="Enable EU local phone detection.")
    msk.add_argument("--stats", action="store_true", help="Print PII hit count to stderr.")

    # ---- serve -------------------------------------------------------------
    srv = sub.add_parser(
        "serve",
        help="Start the REST API server (requires taparash[api]).",
        description=(
            "Start a FastAPI server exposing batch filtering, query protection, "
            "stream ingestion, and health/statistics endpoints."
        ),
    )
    srv.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    srv.add_argument("--port", type=int, default=8000, help="Bind port (default: 8000).")
    srv.add_argument("--config", metavar="FILE", help="Config file (.yaml or .toml).")
    srv.add_argument(
        "--workers", type=int, default=1, help="Number of uvicorn worker processes (default: 1)."
    )
    srv.add_argument("--reload", action="store_true", help="Enable auto-reload (development mode).")

    # ---- version -----------------------------------------------------------
    sub.add_parser("version", help="Print taparash version and exit.")

    return parser


# ---------------------------------------------------------------------------
# I/O helpers
# ---------------------------------------------------------------------------


def _detect_format(path: str) -> str:
    if path == "-":
        return "jsonl"
    lower = path.lower()
    if lower.endswith(".jsonl") or lower.endswith(".ndjson"):
        return "jsonl"
    if lower.endswith(".txt") or lower.endswith(".text"):
        return "txt"
    return "jsonl"  # safest default


def _iter_chunks(path: str, fmt: str, text_field: str) -> Iterator[Tuple[str, dict]]:
    """Yield bounded (text, record) pairs from a file or stdin."""
    if path != "-":
        input_path = Path(path)
        if input_path.stat().st_size > MAX_CLI_FILE_BYTES:
            raise ValueError(f"{path}: file exceeds the 10 MiB input limit.")
        fh: IO = input_path.open(encoding="utf-8")
    else:
        fh = sys.stdin

    total_bytes = 0
    total_records = 0
    try:
        lineno = 0
        while True:
            raw = fh.readline(MAX_CLI_LINE_BYTES + 1)
            if not raw:
                return
            lineno += 1
            line_bytes = len(raw.encode("utf-8"))
            total_bytes += line_bytes
            if line_bytes > MAX_CLI_LINE_BYTES:
                raise ValueError(f"{path}:{lineno}: line exceeds the 1 MiB input limit.")
            if path != "-" and total_bytes > MAX_CLI_FILE_BYTES:
                raise ValueError(f"{path}: file exceeds the 10 MiB input limit.")
            if total_bytes > MAX_CLI_TOTAL_BYTES:
                raise ValueError("input exceeds the 100 MiB total input limit.")
            line = raw.rstrip("\r\n")
            if not line:
                continue
            total_records += 1
            if total_records > MAX_CLI_CHUNKS:
                raise ValueError(f"input exceeds the {MAX_CLI_CHUNKS:,}-record limit.")
            if fmt == "jsonl":
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, RecursionError):
                    print(
                        f"[taparash] warning: skipping malformed JSON on line {lineno}",
                        file=sys.stderr,
                    )
                    continue
                if not isinstance(obj, dict):
                    print(
                        f"[taparash] warning: skipping non-object JSON record on line {lineno}",
                        file=sys.stderr,
                    )
                    continue
                text = obj.get(text_field, "")
                if not isinstance(text, str):
                    print(
                        f"[taparash] warning: skipping non-text {text_field!r} field on line {lineno}",
                        file=sys.stderr,
                    )
                    continue
                yield text, obj
            else:
                yield line, {text_field: line}
    finally:
        if path != "-":
            fh.close()


def _escape_terminal_controls(text: str) -> str:
    """Render terminal control characters visibly instead of emitting them."""
    return "".join(
        f"\\x{ord(char):02x}" if ord(char) < 32 or 127 <= ord(char) <= 159 else char
        for char in text
    )


def _redact_record_values(value):
    """Replace string keys and values recursively when PII masking is off."""
    if isinstance(value, str):
        return "[REDACTED]"
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            safe_key = key if key in {"text", "_taparash_reason"} else "[REDACTED]"
            if safe_key in redacted:
                suffix = 2
                unique_key = f"{safe_key}#{suffix}"
                while unique_key in redacted:
                    suffix += 1
                    unique_key = f"{safe_key}#{suffix}"
                safe_key = unique_key
            redacted[safe_key] = _redact_record_values(item)
        return redacted
    if isinstance(value, list):
        return [_redact_record_values(item) for item in value]
    return "[REDACTED]" if value is not None else None


def _mask_record_values(record: dict, masker, *, fallback_text: str = "") -> Tuple[dict, int]:
    """Mask or redact JSON keys and scalar values recursively."""
    hits = 0

    def mask_string(value: str):
        nonlocal hits
        if masker is None:
            return "[REDACTED]", True
        masked, matches = masker.mask(value)
        hits += len(matches)
        return masked, bool(matches)

    def mask_value(value, *, is_root=False):
        if isinstance(value, str):
            return mask_string(value)[0]
        if isinstance(value, dict):
            masked_items = {}
            for key, item in value.items():
                if is_root and key in {"text", "_taparash_reason"}:
                    masked_key = key
                else:
                    masked_key = mask_string(key)[0] if isinstance(key, str) else key
                if masked_key in masked_items:
                    suffix = 2
                    unique_key = f"{masked_key}#{suffix}"
                    while unique_key in masked_items:
                        suffix += 1
                        unique_key = f"{masked_key}#{suffix}"
                    masked_key = unique_key
                masked_items[masked_key] = mask_value(item)
            return masked_items
        if isinstance(value, list):
            return [mask_value(item) for item in value]
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            masked, matched = mask_string(str(value))
            return masked if matched else value
        if masker is None:
            return "[REDACTED]"
        masked, matched = mask_string(str(value))
        return masked if matched else value

    masked_record = mask_value(record, is_root=True)
    if masker is not None and fallback_text and not masked_record:
        masked_record = {"text": masker.mask(fallback_text)[0]}
    return masked_record, hits


def _write_record(fh: IO, text: str, record: dict, text_field: str, fmt: str) -> None:
    is_terminal = bool(getattr(fh, "isatty", lambda: False)())
    if fmt == "jsonl":
        out = dict(record)
        out[text_field] = text
        fh.write(json.dumps(out, ensure_ascii=bool(is_terminal)) + "\n")
    else:
        if is_terminal:
            text = _escape_terminal_controls(text)
        fh.write(text + "\n")


def _open_output(path: str) -> Tuple[IO, bool]:
    """Return (file_handle, should_close)."""
    if path == "-":
        return sys.stdout, False
    return open(path, "w", encoding="utf-8"), True


# ---------------------------------------------------------------------------
# Command implementations
# ---------------------------------------------------------------------------


def _cmd_filter(args) -> int:
    try:
        from .config import QualityConfig
        from .config_io import load_config_values
        from .pipeline import TaparashFilter
        from .policy_profiles import get_policy_profile_overrides
    except ImportError:
        print(
            "Error: taparash package not installed. Run: pip install taparash",
            file=sys.stderr,
        )
        return 1

    # Apply profile defaults, then explicit config-file values, then CLI overrides.
    kwargs = {}
    if getattr(args, "profile", None):
        try:
            kwargs.update(get_policy_profile_overrides(args.profile))
        except (ValueError, ImportError, FileNotFoundError) as exc:
            print(f"Policy profile error: {exc}", file=sys.stderr)
            return 1
    if getattr(args, "config", None):
        try:
            kwargs.update(load_config_values(args.config))
        except (ValueError, ImportError, FileNotFoundError) as exc:
            print(f"Config file error: {exc}", file=sys.stderr)
            return 1

    if args.min_length is not None:
        kwargs["min_chunk_length"] = args.min_length
    if args.max_length is not None:
        kwargs["max_chunk_length"] = args.max_length
    if args.no_pii:
        kwargs["enable_pii_masking"] = False
    if args.no_dedup:
        kwargs["enable_exact_dedup"] = False
        kwargs["enable_fuzzy_dedup"] = False
    elif args.no_fuzzy:
        kwargs["enable_fuzzy_dedup"] = False
    if args.no_entropy:
        kwargs["enable_entropy_check"] = False
    if args.pii_iban:
        kwargs["pii_mask_iban"] = True
    if args.pii_eu_vat:
        kwargs["pii_mask_eu_vat"] = True
    if args.pii_eu_phone:
        kwargs["pii_mask_eu_phone"] = True
    if args.no_dlq:
        kwargs["enable_dlq"] = False

    try:
        config = QualityConfig(**kwargs)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    pipeline = TaparashFilter(config)
    fmt = args.format if args.format != "auto" else _detect_format(args.input)
    out_fh, close_out = _open_output(args.output)
    rej_fh = open(args.rejected, "w", encoding="utf-8") if args.rejected else None

    accepted = rejected = 0
    input_error = None
    try:
        for text, record in _iter_chunks(args.input, fmt, args.text_field):
            result = pipeline.process_single(text)
            if result.is_valid:
                if fmt == "jsonl":
                    output_record, _ = _mask_record_values(
                        record, getattr(pipeline, "pii_masker", None)
                    )
                    output_record[args.text_field] = result.text
                    if not getattr(pipeline, "pii_masker", None):
                        for key, value in record.items():
                            if key != args.text_field and isinstance(value, (dict, list)):
                                output_record[key] = _redact_record_values(value)
                else:
                    output_record = record
                _write_record(out_fh, result.text, output_record, args.text_field, fmt)
                accepted += 1
            else:
                if rej_fh:
                    rej_record = dict(record)
                    if args.text_field not in rej_record:
                        rej_record[args.text_field] = result.text
                    if fmt == "jsonl":
                        rej_record, _ = _mask_record_values(
                            rej_record, getattr(pipeline, "pii_masker", None)
                        )
                    else:
                        rej_record = {args.text_field: "[REDACTED]"}
                    rej_record["_taparash_reason"] = result.reason_code
                    rej_fh.write(json.dumps(rej_record, ensure_ascii=False) + "\n")
                rejected += 1
    except (OSError, UnicodeError, ValueError) as exc:
        input_error = exc
    finally:
        if close_out:
            out_fh.close()
        if rej_fh:
            rej_fh.close()

    if input_error is not None:
        print(f"Input error: {input_error}", file=sys.stderr)
        return 1

    if args.stats:
        total = accepted + rejected
        rate = f"{accepted / total * 100:.1f}%" if total else "n/a"
        print(
            f"Processed: {total}  Accepted: {accepted}  Rejected: {rejected}  ({rate})",
            file=sys.stderr,
        )

    return 0


def _iter_check_chunks(
    path: Path, text_field: str, total_bytes_read: Optional[List[int]] = None
) -> Iterator[str]:
    """Yield chunks while enforcing per-file, aggregate byte, and line limits."""
    if total_bytes_read is None:
        total_bytes_read = [0]
    if path.stat().st_size > MAX_CLI_FILE_BYTES:
        raise ValueError(f"{path}: file exceeds the 10 MiB check limit.")
    suffix = path.suffix.lower()
    if suffix in {".jsonl", ".ndjson"}:
        total_bytes = 0
        with path.open(encoding="utf-8") as fh:
            lineno = 0
            while True:
                raw = fh.readline(MAX_CLI_LINE_BYTES + 1)
                if not raw:
                    return
                lineno += 1
                line_bytes = len(raw.encode("utf-8"))
                total_bytes += line_bytes
                total_bytes_read[0] += line_bytes
                if total_bytes_read[0] > MAX_CLI_TOTAL_BYTES:
                    raise ValueError("input exceeds the 100 MiB aggregate check limit.")
                if line_bytes > MAX_CLI_LINE_BYTES:
                    raise ValueError(f"{path}:{lineno}: line exceeds the 1 MiB input limit.")
                if total_bytes > MAX_CLI_FILE_BYTES:
                    raise ValueError(f"{path}: file exceeds the 10 MiB check limit.")
                if not raw.strip():
                    continue
                try:
                    record = json.loads(raw)
                except (json.JSONDecodeError, RecursionError) as exc:
                    detail = (
                        exc.msg
                        if isinstance(exc, json.JSONDecodeError)
                        else "maximum nesting exceeded"
                    )
                    raise ValueError(f"{path}:{lineno}: invalid JSON: {detail}") from exc
                if not isinstance(record, dict) or text_field not in record:
                    raise ValueError(
                        f"{path}:{lineno}: expected a JSON object with {text_field!r}."
                    )
                if not isinstance(record[text_field], str):
                    raise ValueError(f"{path}:{lineno}: field {text_field!r} must contain text.")
                if lineno > MAX_CLI_CHUNKS:
                    raise ValueError(f"{path}: input exceeds the {MAX_CLI_CHUNKS:,}-record limit.")
                yield record[text_field]

    with path.open("rb") as fh:
        raw_content = fh.read(MAX_CLI_FILE_BYTES + 1)
    total_bytes_read[0] += len(raw_content)
    if total_bytes_read[0] > MAX_CLI_TOTAL_BYTES:
        raise ValueError("input exceeds the 100 MiB aggregate check limit.")
    if len(raw_content) > MAX_CLI_FILE_BYTES:
        raise ValueError(f"{path}: file exceeds the 10 MiB check limit.")
    content = raw_content.decode("utf-8")
    if suffix in {".txt", ".text"}:
        chunks = (line.strip() for line in io.StringIO(content) if line.strip())
    else:

        def iter_paragraphs():
            start = 0
            for match in re.finditer(r"\n[ \t\r]*\n", content):
                part = content[start : match.start()].strip()
                if part:
                    yield part
                start = match.end()
            part = content[start:].strip()
            if part:
                yield part

        chunks = iter_paragraphs()

    chunk_count = 0
    for chunk in chunks:
        chunk_count += 1
        if chunk_count > MAX_CLI_CHUNKS:
            raise ValueError(f"{path}: input exceeds the {MAX_CLI_CHUNKS:,}-chunk check limit.")
        yield chunk


def _cmd_check(args) -> int:
    try:
        from .config import QualityConfig
        from .config_io import load_config_values
        from .pipeline import TaparashFilter
        from .policy_profiles import get_policy_profile_overrides
    except ImportError:
        print(
            "Error: taparash package not installed. Run: pip install taparash",
            file=sys.stderr,
        )
        return 1

    if args.min_score is not None and not 0 <= args.min_score <= 100:
        print("Configuration error: --min-score must be between 0 and 100.", file=sys.stderr)
        return 1

    kwargs = {}
    if args.profile:
        try:
            kwargs.update(get_policy_profile_overrides(args.profile))
        except ValueError as exc:
            print(f"Policy profile error: {exc}", file=sys.stderr)
            return 1
    if args.config:
        try:
            kwargs.update(load_config_values(args.config))
        except (ValueError, ImportError, FileNotFoundError) as exc:
            print(f"Config file error: {exc}", file=sys.stderr)
            return 1
    kwargs["enable_dlq"] = False
    kwargs["metrics_callback"] = None
    if args.no_pii:
        kwargs["enable_pii_masking"] = False
    if args.no_dedup:
        kwargs["enable_exact_dedup"] = False
        kwargs["enable_fuzzy_dedup"] = False
    elif args.no_fuzzy:
        kwargs["enable_fuzzy_dedup"] = False
    if args.no_entropy:
        kwargs["enable_entropy_check"] = False
    if args.min_length is not None:
        kwargs["min_chunk_length"] = args.min_length
    if args.max_length is not None:
        kwargs["max_chunk_length"] = args.max_length

    try:
        config = QualityConfig(**kwargs)
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    source = Path(args.input)
    supported = {".txt", ".text", ".md", ".markdown", ".rst", ".jsonl", ".ndjson"}
    try:
        if source.is_file():
            candidates = [source] if source.suffix.lower() in supported else []
        elif source.is_dir():
            candidates = []
            entries_seen = 0
            for path in source.rglob("*"):
                entries_seen += 1
                if entries_seen > MAX_CLI_ENTRIES:
                    raise ValueError(
                        f"input exceeds the {MAX_CLI_ENTRIES:,}-entry directory check limit."
                    )
                if path.is_file() and path.suffix.lower() in supported:
                    candidates.append(path)
        else:
            candidates = []

        paths = []
        total_input_bytes = 0
        for path in candidates:
            size = path.stat().st_size
            if size > MAX_CLI_FILE_BYTES:
                raise ValueError(f"{path}: file exceeds the 10 MiB check limit.")
            if len(paths) >= MAX_CLI_FILES:
                raise ValueError(f"input exceeds the {MAX_CLI_FILES:,}-file check limit.")
            if total_input_bytes + size > MAX_CLI_TOTAL_BYTES:
                raise ValueError("input exceeds the 100 MiB aggregate check limit.")
            paths.append(path)
            total_input_bytes += size
        paths.sort()
    except (OSError, ValueError) as exc:
        print(f"Input error: {exc}", file=sys.stderr)
        return 1
    if not paths:
        print(f"Input error: no supported input files found at {source}.", file=sys.stderr)
        return 1

    pipeline = TaparashFilter(config)
    summary = {
        "files": len(paths),
        "total": 0,
        "accepted": 0,
        "rejected": 0,
        "pii_hits": 0,
        "low_score": 0,
        "minimum_score": args.min_score,
        "rejection_reasons": {},
    }
    total_bytes_read = [0]
    try:
        for path in paths:
            for text in _iter_check_chunks(path, args.text_field, total_bytes_read):
                if summary["total"] >= MAX_CLI_CHUNKS:
                    raise ValueError(f"input exceeds the {MAX_CLI_CHUNKS:,}-chunk check limit.")
                result = pipeline.process_single(text)
                summary["total"] += 1
                summary["accepted" if result.is_valid else "rejected"] += 1
                summary["pii_hits"] += int(result.metadata.get("pii_masked_count", 0) or 0)
                if result.reason_code:
                    reasons = summary["rejection_reasons"]
                    reasons[result.reason_code] = reasons.get(result.reason_code, 0) + 1
                if args.min_score is not None and result.metadata["quality_score"] < args.min_score:
                    summary["low_score"] += 1
    except (OSError, ValueError) as exc:
        print(f"Input error: {exc}", file=sys.stderr)
        return 1

    if summary["total"] == 0:
        print("Input error: no text chunks found in the selected files.", file=sys.stderr)
        return 1

    failures = []
    if "pii-hit" in args.fail_on and summary["pii_hits"]:
        failures.append("PII detected and masked")
    if "rejected" in args.fail_on and summary["rejected"]:
        failures.append("chunks rejected")
    if summary["low_score"]:
        failures.append(f"{summary['low_score']} chunk(s) below minimum score")

    if args.json_output:
        print(json.dumps({**summary, "failures": failures}, sort_keys=True))
    else:
        status = "FAILED" if failures else "PASSED"
        print(
            f"{status}: {summary['total']} chunks in {summary['files']} file(s); "
            f"{summary['accepted']} accepted, {summary['rejected']} rejected, "
            f"{summary['pii_hits']} PII hit(s), {summary['low_score']} below score threshold."
        )
        if summary["rejection_reasons"]:
            reasons = ", ".join(
                f"{reason}={count}"
                for reason, count in sorted(summary["rejection_reasons"].items())
            )
            print(f"  Rejection reasons: {reasons}")
        for failure in failures:
            print(f"  - {failure}")
    return 1 if failures else 0


def _cmd_serve(args) -> int:
    try:
        import uvicorn
        from taparash.server import create_app
    except ImportError as exc:
        print(
            f"Error: {exc}\nInstall the API extra: pip install taparash[api]",
            file=sys.stderr,
        )
        return 1

    config = None
    if getattr(args, "config", None):
        try:
            from taparash.config_io import load_config

            config = load_config(args.config)
        except (ValueError, ImportError, FileNotFoundError) as exc:
            print(f"Config file error: {exc}", file=sys.stderr)
            return 1

    try:
        app = create_app(config)
    except RuntimeError as exc:
        print(f"API startup error: {exc}", file=sys.stderr)
        return 1
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        workers=args.workers if not args.reload else 1,
        reload=args.reload,
    )
    return 0


def _cmd_mask(args) -> int:
    try:
        from taparash.core.pii import PIIMasker
    except ImportError:
        print("Error: taparash package not installed.", file=sys.stderr)
        return 1

    masker = PIIMasker(
        mask_emails=True,
        mask_phones=True,
        mask_credit_cards=True,
        mask_ssn=True,
        mask_dates=True,
        mask_iban=args.pii_iban,
        mask_eu_vat=args.pii_eu_vat,
        mask_eu_phone=args.pii_eu_phone,
    )
    fmt = args.format if args.format != "auto" else _detect_format(args.input)
    out_fh, close_out = _open_output(args.output)
    total_hits = 0

    try:
        for text, record in _iter_chunks(args.input, fmt, args.text_field):
            masked_record, record_hits = _mask_record_values(record, masker, fallback_text=text)
            masked = masked_record.get(args.text_field, "")
            if args.text_field not in masked_record:
                masked_record[args.text_field] = masker.mask(text)[0]
            total_hits += record_hits
            _write_record(out_fh, masked, masked_record, args.text_field, fmt)
    finally:
        if close_out:
            out_fh.close()

    if args.stats:
        print(f"PII hits: {total_hits}", file=sys.stderr)

    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    if args.command == "version":
        try:
            from taparash import __version__

            print(f"taparash {__version__}")
        except ImportError:
            print("taparash (version unknown)")
        return

    if args.command == "filter":
        sys.exit(_cmd_filter(args))

    if args.command == "check":
        sys.exit(_cmd_check(args))

    if args.command == "mask":
        sys.exit(_cmd_mask(args))

    if args.command == "serve":
        sys.exit(_cmd_serve(args))


if __name__ == "__main__":
    main()
