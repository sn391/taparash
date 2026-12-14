"""Tests for the taparash CLI (src/taparash/cli.py).

Uses the argparse interface directly — no subprocess overhead.
Stdout / stderr are captured with io.StringIO.
"""

import io
import json
import os
import sys
import tempfile

import pytest
from taparash.cli import _build_parser, _cmd_filter, _cmd_mask, main

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def run_cli(*argv, stdin_text: str = "") -> tuple:
    """Run the CLI with the given argv and return (stdout, stderr, exit_code)."""
    old_stdin = sys.stdin
    old_stdout = sys.stdout
    old_stderr = sys.stderr
    old_argv = sys.argv

    sys.stdin = io.StringIO(stdin_text)
    out = io.StringIO()
    err = io.StringIO()
    sys.stdout = out
    sys.stderr = err
    sys.argv = ["taparash", *argv]

    exit_code = 0
    try:
        main()
    except SystemExit as e:
        exit_code = int(e.code) if e.code is not None else 0
    finally:
        sys.stdin = old_stdin
        sys.stdout = old_stdout
        sys.stderr = old_stderr
        sys.argv = old_argv

    return out.getvalue(), err.getvalue(), exit_code


def make_jsonl(*texts) -> str:
    return "\n".join(json.dumps({"text": t}) for t in texts) + "\n"


def make_txt(*texts) -> str:
    return "\n".join(texts) + "\n"


# ---------------------------------------------------------------------------
# version command
# ---------------------------------------------------------------------------


def test_version_command():
    stdout, _, code = run_cli("version")
    assert code == 0
    assert "taparash" in stdout


# ---------------------------------------------------------------------------
# filter — basic I/O
# ---------------------------------------------------------------------------


def test_filter_stdin_stdout_jsonl():
    chunks = [
        "This is a clean and valid text chunk for the pipeline test.",
        "Another valid piece of content that should pass all gates.",
    ]
    stdin = make_jsonl(*chunks)
    stdout, _, code = run_cli("filter", "-", "--no-dlq", stdin_text=stdin)
    assert code == 0
    lines = [l for l in stdout.strip().split("\n") if l]
    assert len(lines) == 2
    for line in lines:
        obj = json.loads(line)
        assert "text" in obj


def test_filter_txt_format():
    stdin = make_txt(
        "Valid text chunk that is definitely long enough to pass the filter.",
        "Another valid line for the test pipeline run here.",
    )
    stdout, _, code = run_cli("filter", "-", "--format", "txt", "--no-dlq", stdin_text=stdin)
    assert code == 0
    lines = [l for l in stdout.strip().split("\n") if l]
    assert len(lines) == 2


def test_filter_skips_deeply_nested_jsonl_record_and_continues(tmp_path):
    deep = "[" * 2000 + "0" + "]" * 2000
    valid = json.dumps({"text": "This valid record should continue after deeply nested JSON."})
    source = tmp_path / "deep-filter.jsonl"
    source.write_text(deep + "\n" + valid + "\n", encoding="utf-8")
    stdout, stderr, code = run_cli("filter", str(source), "--no-dlq", "--no-entropy")
    assert code == 0
    assert "skipping malformed JSON on line 1" in stderr
    assert len([line for line in stdout.splitlines() if line]) == 1


def test_filter_skips_invalid_jsonl_records_without_crashing():
    stdin = '[]\nnull\n{"text": 123}\n{bad json\n' + make_jsonl(
        "A valid final line that should still be filtered normally."
    )
    stdout, stderr, code = run_cli("filter", "-", "--no-dlq", stdin_text=stdin)

    assert code == 0
    assert len([line for line in stdout.splitlines() if line]) == 1
    assert "non-object JSON record on line 1" in stderr
    assert "non-object JSON record on line 2" in stderr
    assert "non-text 'text' field on line 3" in stderr
    assert "skipping malformed JSON on line 4" in stderr


def test_filter_rejects_oversized_stdin_line():
    from taparash.cli import MAX_CLI_LINE_BYTES

    _, stderr, code = run_cli("filter", "-", "--no-dlq", stdin_text="x" * (MAX_CLI_LINE_BYTES + 1))
    assert code == 1
    assert "line exceeds the 1 MiB input limit" in stderr


def test_filter_bounds_jsonl_record_count(tmp_path):
    from taparash.cli import MAX_CLI_CHUNKS

    source = tmp_path / "many.jsonl"
    source.write_text('{"text":"ok"}\n' * (MAX_CLI_CHUNKS + 1), encoding="utf-8")
    _, stderr, code = run_cli("filter", str(source), "--no-dlq")
    assert code == 1
    assert "100,000-record limit" in stderr


def test_filter_rejects_short_chunks():
    stdin = make_jsonl("Too short.", "This line is long enough to make it through the length gate.")
    stdout, _, code = run_cli("filter", "-", "--no-dlq", stdin_text=stdin)
    assert code == 0
    lines = [l for l in stdout.strip().split("\n") if l]
    assert len(lines) == 1
    assert "long enough" in json.loads(lines[0])["text"]


def test_filter_min_length_override():
    stdin = make_jsonl("ok")  # 2 chars — rejected by default (min=20), pass with min=1
    stdout, _, code = run_cli("filter", "-", "--min-length", "1", "--no-dlq", stdin_text=stdin)
    assert code == 0
    lines = [l for l in stdout.strip().split("\n") if l]
    assert len(lines) == 1


def test_filter_deduplication():
    text = "This is an exact duplicate sentence for testing the dedup gate here."
    stdin = make_jsonl(text, text)
    stdout, _, code = run_cli("filter", "-", "--no-dlq", stdin_text=stdin)
    assert code == 0
    lines = [l for l in stdout.strip().split("\n") if l]
    assert len(lines) == 1


def test_filter_no_dedup_flag():
    text = "This is an exact duplicate sentence for testing the dedup gate here."
    stdin = make_jsonl(text, text)
    stdout, _, code = run_cli("filter", "-", "--no-dedup", "--no-dlq", stdin_text=stdin)
    assert code == 0
    lines = [l for l in stdout.strip().split("\n") if l]
    assert len(lines) == 2  # both pass when dedup disabled


def test_filter_policy_profile_masks_european_identifiers():
    stdin = make_jsonl("Wire transfer to GB29NWBK60161331926819 should be completed promptly.")
    stdout, stderr, code = run_cli(
        "filter",
        "-",
        "--profile",
        "gdpr-rag",
        "--no-entropy",
        "--no-dlq",
        stdin_text=stdin,
    )
    assert code == 0, stderr
    filtered = json.loads(stdout.strip())["text"]
    assert "GB29NWBK60161331926819" not in filtered
    assert "[REDACTED]" in filtered


def test_filter_config_values_override_policy_profile():
    config_path = tempfile.NamedTemporaryFile(
        suffix=".toml", delete=False, mode="w", encoding="utf-8"
    )
    config_path.write("enable_pii_masking = false\nenable_dlq = false\nentropy_threshold = 5.5\n")
    config_path.close()
    stdin = make_jsonl("Contact admin@example.com for assistance with your account.")
    try:
        stdout, stderr, code = run_cli(
            "filter",
            "-",
            "--profile",
            "gdpr-rag",
            "--config",
            config_path.name,
            stdin_text=stdin,
        )
        assert code == 0, stderr
        assert "admin@example.com" in json.loads(stdout.strip())["text"]
    finally:
        os.unlink(config_path.name)


def test_filter_unknown_policy_profile_fails_clearly():
    stdout, stderr, code = run_cli(
        "filter", "-", "--profile", "unknown", stdin_text=make_jsonl("Valid chunk content.")
    )
    assert code == 1
    assert stdout == ""
    assert "Unknown policy profile" in stderr


def test_check_fails_on_pii_and_reports_machine_readable_summary():
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "policy.md")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("Contact qa@example.com for assistance with this account.\n")
        stdout, stderr, code = run_cli(
            "check", folder, "--fail-on", "pii-hit", "--no-entropy", "--json"
        )

    assert code == 1
    assert stderr == ""
    summary = json.loads(stdout)
    assert summary["total"] == 1
    assert summary["pii_hits"] == 1
    assert summary["failures"] == ["PII detected and masked"]


def test_check_passes_clean_input_and_can_gate_on_score():
    import tempfile

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "clean.txt")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("A clear and useful policy paragraph for the retrieval pipeline.\n")
        stdout, _, code = run_cli(
            "check", path, "--fail-on", "rejected", "--no-entropy", "--min-score", "80"
        )

    assert code == 0
    assert "PASSED:" in stdout


def test_check_skips_non_object_jsonl_records_with_clear_error():
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "records.jsonl")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("[]\n")
        stdout, stderr, code = run_cli("check", path)

    assert code == 1
    assert stdout == ""
    assert "expected a JSON object" in stderr


def test_check_rejects_oversized_jsonl_line(tmp_path):
    from taparash.cli import MAX_CLI_LINE_BYTES

    path = tmp_path / "large-record.jsonl"
    path.write_text('{"text":"' + "x" * MAX_CLI_LINE_BYTES + '"}\n', encoding="utf-8")
    _, stderr, code = run_cli("check", str(path))
    assert code == 1
    assert "line exceeds the 1 MiB input limit" in stderr


def test_check_bounds_unsupported_directory_entries(tmp_path):
    from taparash.cli import MAX_CLI_ENTRIES

    for index in range(MAX_CLI_ENTRIES + 1):
        (tmp_path / f"unsupported-{index:06}.bin").touch()
    _, stderr, code = run_cli("check", str(tmp_path))
    assert code == 1
    assert "100,000-entry directory check limit" in stderr


def test_check_rejects_oversized_files_and_directories(tmp_path):
    from taparash.cli import MAX_CLI_FILE_BYTES, MAX_CLI_FILES

    oversized = tmp_path / "large.txt"
    oversized.write_bytes(b"x" * (MAX_CLI_FILE_BYTES + 1))
    _, stderr, code = run_cli("check", str(oversized))
    assert code == 1
    assert "10 MiB check limit" in stderr

    for index in range(MAX_CLI_FILES + 1):
        (tmp_path / f"{index:04}.txt").write_text("small\n", encoding="utf-8")
    _, stderr, code = run_cli("check", str(tmp_path))
    assert code == 1
    assert "1,000-file check limit" in stderr


def test_check_rejects_empty_corpus_and_invalid_minimum_score():
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "empty.txt")
        with open(path, "w", encoding="utf-8"):
            pass
        _, empty_error, empty_code = run_cli("check", path)
        _, score_error, score_code = run_cli("check", path, "--min-score", "101")

    assert empty_code == 1
    assert "no text chunks" in empty_error
    assert score_code == 1
    assert "--min-score must be between 0 and 100" in score_error


def test_filter_custom_text_field():
    record = json.dumps({"content": "This is a valid piece of content for the test pipeline."})
    stdin = record + "\n"
    stdout, _, code = run_cli(
        "filter", "-", "--text-field", "content", "--no-dlq", stdin_text=stdin
    )
    assert code == 0
    lines = [l for l in stdout.strip().split("\n") if l]
    assert len(lines) == 1
    assert "content" in json.loads(lines[0])


def test_filter_accepted_jsonl_masks_pii_across_metadata():
    record = {
        "text": "This text is long enough to be accepted by the quality gates.",
        "contact": "secret@example.com",
        "nested": {"phone": "+1-800-555-0100"},
    }
    stdout, _, code = run_cli("filter", "-", "--no-dlq", stdin_text=json.dumps(record) + "\n")
    assert code == 0
    output = json.loads(stdout)
    assert "secret@example.com" not in json.dumps(output)
    assert "+1-800-555-0100" not in json.dumps(output)


def test_filter_stats_output():
    stdin = make_jsonl(
        "Valid content that passes all quality gates in the pipeline.",
        "x",  # too short → rejected
    )
    _, stderr, code = run_cli("filter", "-", "--no-dlq", "--stats", stdin_text=stdin)
    assert code == 0
    assert "Processed:" in stderr
    assert "Accepted:" in stderr


def test_filter_rejected_file_masks_pii_in_every_field(tmp_path):
    record = {
        "text": "A normal length chunk that will be rejected as a duplicate.",
        "contact": "secret@example.com",
        "nested": {"phone": "+1-800-555-0100"},
    }
    stdin = json.dumps(record) + "\n" + json.dumps(record) + "\n"
    rej_path = str(tmp_path / "rejected.jsonl")
    stdout, _, code = run_cli("filter", "-", "--rejected", rej_path, "--no-dlq", stdin_text=stdin)
    assert code == 0
    with open(rej_path, encoding="utf-8") as f:
        rej_lines = [line for line in f.read().strip().split("\n") if line]
    assert len(rej_lines) == 1
    rej_obj = json.loads(rej_lines[0])
    assert "_taparash_reason" in rej_obj
    assert "secret@example.com" not in json.dumps(rej_obj)
    assert "+1-800-555-0100" not in json.dumps(rej_obj)


def test_filter_jsonl_masks_pii_in_keys_and_numeric_fields():
    record = {
        "text": "A valid record with sufficient text to pass configured quality checks.",
        "alice@example.com": "contact field",
        "numeric": 4155550123,
    }
    stdout, _, code = run_cli(
        "filter",
        "-",
        "--no-dlq",
        "--no-entropy",
        "--no-dedup",
        "--no-fuzzy",
        stdin_text=json.dumps(record) + "\n",
    )
    assert code == 0
    output = json.loads(stdout.splitlines()[0])
    assert "alice@example.com" not in json.dumps(output)
    assert "4155550123" not in json.dumps(output)


def test_filter_jsonl_redacts_metadata_when_pii_is_disabled():
    record = {
        "text": "A valid record with sufficient text to pass configured quality checks.",
        "email": "secret@example.com",
        "nested": {"owner": "admin@example.org"},
    }
    stdout, _, code = run_cli(
        "filter",
        "-",
        "--no-dlq",
        "--no-entropy",
        "--no-dedup",
        "--no-fuzzy",
        "--no-pii",
        stdin_text=json.dumps(record) + "\n",
    )
    assert code == 0
    output = json.loads(stdout.splitlines()[0])
    assert output["[REDACTED]"] == "[REDACTED]"
    assert output["nested"]["[REDACTED]"] == "[REDACTED]"
    assert "secret@example.com" not in json.dumps(output)


def test_mask_jsonl_masks_pii_in_keys_and_numeric_values():
    record = {
        "text": "A normal text record for testing masking of structured fields.",
        "alice@example.com": "ordinary value",
        "numeric": 4155550123,
        "nested": {"+1-800-555-0100": 2025550198},
    }
    stdout, _, code = run_cli(
        "mask", "-", "--format", "jsonl", stdin_text=json.dumps(record) + "\n"
    )
    assert code == 0
    output = json.loads(stdout)
    serialized = json.dumps(output)
    assert output["text"]
    assert "alice@example.com" not in serialized
    assert "+1-800-555-0100" not in serialized
    assert "4155550123" not in serialized
    assert "2025550198" not in serialized
    assert any(key.startswith("[EMAIL") or key.startswith("[") for key in output)


def test_mask_jsonl_handles_key_collisions_after_masking():
    record = {"alice@example.com": "first", "bob@example.com": "second"}
    stdout, _, code = run_cli(
        "mask",
        "-",
        "--format",
        "jsonl",
        "--text-field",
        "missing",
        stdin_text=json.dumps(record) + "\n",
    )
    assert code == 0
    output = json.loads(stdout)
    assert len(output) == 3  # two masked keys plus the requested text field
    assert len(set(output)) == 3
    assert "alice@example.com" not in json.dumps(output)
    assert "bob@example.com" not in json.dumps(output)


def test_filter_jsonl_masks_pii_in_accepted_metadata():
    record = {
        "text": "A valid record with sufficient text to pass the configured quality checks.",
        "email": "secret@example.com",
        "nested": {"owner": "admin@example.org"},
    }
    stdout, _, code = run_cli(
        "filter",
        "-",
        "--no-dlq",
        "--no-entropy",
        "--no-dedup",
        "--no-fuzzy",
        stdin_text=json.dumps(record) + "\n",
    )
    assert code == 0
    output = json.loads(stdout.splitlines()[0])
    assert "secret@example.com" not in json.dumps(output)
    assert "admin@example.org" not in json.dumps(output)


def test_filter_skips_deeply_nested_json_and_continues(tmp_path):
    deep = "[" * 2000 + "0" + "]" * 2000
    valid = json.dumps({"text": "A valid later record that should still be processed."})
    source = tmp_path / "deep.jsonl"
    source.write_text(deep + "\n" + valid + "\n", encoding="utf-8")
    stdout, stderr, code = run_cli("filter", str(source), "--no-dlq")

    assert code == 0
    assert "skipping malformed JSON on line 1" in stderr
    assert len([line for line in stdout.splitlines() if line]) == 1


def test_filter_rejected_file_redacts_record_when_pii_gate_is_disabled(tmp_path):
    secret_record = {
        "text": "A normal length chunk that will be rejected as a duplicate.",
        "owner": "admin@example.com",
    }
    stdin = json.dumps(secret_record) + "\n" + json.dumps(secret_record) + "\n"
    rejected = tmp_path / "rejected.jsonl"
    _, _, code = run_cli(
        "filter", "-", "--no-pii", "--no-dlq", "--rejected", str(rejected), stdin_text=stdin
    )
    assert code == 0
    item = json.loads(rejected.read_text(encoding="utf-8"))
    assert item["text"] == "[REDACTED]"
    assert item["[REDACTED]"] == "[REDACTED]"
    assert "admin@example.com" not in json.dumps(item)


def test_write_record_neutralizes_controls_for_terminal_only():
    from taparash.cli import _write_record

    class _Terminal:
        def __init__(self):
            self.value = ""

        def isatty(self):
            return True

        def write(self, value):
            self.value += value

    terminal = _Terminal()
    _write_record(terminal, "hello\x1b[31mred\x1b[0m", {"other": "\x1b"}, "text", "txt")
    assert terminal.value == r"hello\x1b[31mred\x1b[0m" + "\n"

    terminal_json = _Terminal()
    _write_record(terminal_json, "text", {"other": "\x1b"}, "text", "jsonl")
    assert "\\u001b" in terminal_json.value

    class _Pipe(_Terminal):
        def isatty(self):
            return False

    pipe = _Pipe()
    _write_record(pipe, "raw\x1b", {}, "text", "txt")
    assert pipe.value == "raw\x1b\n"


def test_filter_output_to_file():
    stdin = make_jsonl("This is valid content that passes all the quality gates.")
    with tempfile.NamedTemporaryFile(suffix=".jsonl", delete=False, mode="w") as out_f:
        out_path = out_f.name

    try:
        _, _, code = run_cli("filter", "-", out_path, "--no-dlq", stdin_text=stdin)
        assert code == 0
        with open(out_path, encoding="utf-8") as f:
            lines = [l for l in f.read().strip().split("\n") if l]
        assert len(lines) == 1
    finally:
        os.unlink(out_path)


# ---------------------------------------------------------------------------
# filter — European PII flags
# ---------------------------------------------------------------------------


def test_filter_pii_iban_flag():
    stdin = make_jsonl("Wire transfer to GB29NWBK60161331926819 must arrive by end of day.")
    stdout, _, code = run_cli(
        "filter", "-", "--pii-iban", "--no-dlq", "--no-entropy", stdin_text=stdin
    )
    assert code == 0
    lines = [l for l in stdout.strip().split("\n") if l]
    assert len(lines) == 1
    assert "GB29NWBK60161331926819" not in json.loads(lines[0])["text"]


def test_filter_pii_eu_vat_flag():
    stdin = make_jsonl("Supplier VAT number is DE123456789 per the invoice.")
    stdout, _, code = run_cli(
        "filter", "-", "--pii-eu-vat", "--no-dlq", "--no-entropy", stdin_text=stdin
    )
    assert code == 0
    lines = [l for l in stdout.strip().split("\n") if l]
    assert len(lines) == 1
    assert "DE123456789" not in json.loads(lines[0])["text"]


# ---------------------------------------------------------------------------
# mask command
# ---------------------------------------------------------------------------


def test_check_rechecks_aggregate_bytes_while_reading(tmp_path, monkeypatch):
    from taparash.cli import MAX_CLI_TOTAL_BYTES

    first = tmp_path / "first.md"
    second = tmp_path / "second.md"
    first.write_text("first content", encoding="utf-8")

    from taparash.cli import _iter_check_chunks

    counter = [MAX_CLI_TOTAL_BYTES - 4]
    with pytest.raises(ValueError, match="aggregate check limit"):
        list(_iter_check_chunks(first, "text", counter))


def test_check_skips_no_deep_jsonl_silently(tmp_path):
    from taparash.cli import _iter_check_chunks

    path = tmp_path / "deep.jsonl"
    path.write_text("[" * 2000 + "0" + "]" * 2000 + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="maximum nesting exceeded"):
        list(_iter_check_chunks(path, "text"))


def test_check_chunk_limit_is_enforced_without_materializing_splits(tmp_path):
    from taparash.cli import MAX_CLI_CHUNKS, _iter_check_chunks

    path = tmp_path / "many-paragraphs.md"
    path.write_text("\n\n".join("x" for _ in range(MAX_CLI_CHUNKS + 1)), encoding="utf-8")
    chunks = _iter_check_chunks(path, "text")
    for _ in range(MAX_CLI_CHUNKS):
        assert next(chunks) == "x"
    with pytest.raises(ValueError, match="100,000-chunk check limit"):
        next(chunks)


def test_mask_jsonl_masks_pii_in_non_text_and_nested_fields():
    record = {
        "text": "A sufficiently long text query to exercise the JSONL mask command.",
        "email": "secret@example.com",
        "nested": {"phone": "+1-800-555-0100"},
        "tags": ["Owner: admin@example.org", 7],
    }
    stdout, _, code = run_cli(
        "mask", "-", "--format", "jsonl", stdin_text=json.dumps(record) + "\n"
    )

    assert code == 0
    masked = json.loads(stdout)
    assert "secret@example.com" not in json.dumps(masked)
    assert "+1-800-555-0100" not in json.dumps(masked)
    assert "admin@example.org" not in json.dumps(masked)
    assert masked["tags"][1] == 7


def test_mask_command_basic():
    stdin = make_txt("Contact us at secret@example.com for more details here.")
    stdout, _, code = run_cli("mask", "-", "--format", "txt", stdin_text=stdin)
    assert code == 0
    assert "secret@example.com" not in stdout
    assert "[REDACTED]" in stdout


def test_mask_command_stats():
    stdin = make_txt("Email admin@test.org or call +1-800-555-0100 for support.")
    _, stderr, code = run_cli("mask", "-", "--format", "txt", "--stats", stdin_text=stdin)
    assert code == 0
    assert "PII hits:" in stderr


def test_mask_pii_iban_opt_in():
    stdin = make_txt("Account GB29NWBK60161331926819 is the destination.")
    # With --pii-iban: full IBAN replaced as a single [REDACTED] token
    stdout_yes, _, _ = run_cli("mask", "-", "--format", "txt", "--pii-iban", stdin_text=stdin)
    assert "GB29NWBK60161331926819" not in stdout_yes
    assert "[REDACTED]" in stdout_yes
    # The IBAN pattern fires before the phone sub-match, so only one token appears
    assert stdout_yes.count("[REDACTED]") == 1


# ---------------------------------------------------------------------------
# help / parser smoke tests
# ---------------------------------------------------------------------------


def test_help_does_not_crash():
    parser = _build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--help"])
    assert exc_info.value.code == 0


def test_filter_help_does_not_crash():
    parser = _build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["filter", "--help"])
    assert exc_info.value.code == 0
