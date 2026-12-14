"""Regression tests ensuring the DLQ never stores rejected content."""

import sqlite3
from pathlib import Path

import pytest
from taparash.config import FilterResult

from taparash import DeadLetterQueue


def _result(text: str, reason_code: str) -> FilterResult:
    return FilterResult(
        text=f"processed {text}",
        original_text=text,
        is_valid=False,
        reason_code=reason_code,
        reason_detail=f"sensitive detail for {text}",
        metadata={
            "pii_masked_count": 2,
            "entropy": 4.2,
            "sensitive_value": text,
        },
    )


def test_single_and_batch_rejections_store_no_content_or_metadata(tmp_path: Path) -> None:
    db_path = tmp_path / "dlq.db"
    dlq = DeadLetterQueue(str(db_path))

    dlq.log_rejection(_result("secret-single@example.com", "PII"))
    dlq.log_batch(
        [
            _result("secret-batch-one@example.com", "PII"),
            _result("secret-batch-two@example.com", "LENGTH_TOO_SHORT"),
        ]
    )

    rows = dlq.get_recent_rejections(limit=10)
    assert len(rows) == 3
    assert {row["reason_code"] for row in rows} == {"PII", "LENGTH_TOO_SHORT"}
    for row in rows:
        assert row["original_text"] == "[REDACTED]"
        assert row["processed_text"] is None
        assert row["reason_detail"] is None
        assert row["metadata"] == "{}"
        assert row["text_length"] is None
        assert row["pii_masked_count"] == 0
        assert row["entropy"] is None

    conn = sqlite3.connect(db_path)
    try:
        stored_values = " ".join(
            str(value) for row in conn.execute("SELECT * FROM rejected_chunks") for value in row
        )
    finally:
        conn.close()
    assert "secret-single@example.com" not in stored_values
    assert "secret-batch-one@example.com" not in stored_values
    assert "secret-batch-two@example.com" not in stored_values
    assert "sensitive detail" not in stored_values


def test_dlq_health_check_reports_writable_database(tmp_path: Path) -> None:
    dlq = DeadLetterQueue(str(tmp_path / "health.db"))
    assert dlq.verify_storage() is True


def test_purge_database_files_checkpoints_and_vacuums(tmp_path: Path) -> None:
    dlq = DeadLetterQueue(str(tmp_path / "maintenance.db"))
    dlq.log_rejection(_result("private@example.com", "PII"))
    assert dlq.purge_database_files() == {"checkpointed": True, "vacuumed": True}
    assert dlq.get_total_rejections() == 1


def test_dlq_health_check_fails_for_missing_database(tmp_path: Path) -> None:
    dlq = DeadLetterQueue(str(tmp_path / "health.db"))
    (tmp_path / "health.db").unlink()
    (tmp_path / "health.db").mkdir()
    with pytest.raises(sqlite3.OperationalError):
        dlq.verify_storage()


def test_export_requires_filename_and_will_not_overwrite_existing_file(
    tmp_path: Path, monkeypatch
) -> None:
    dlq = DeadLetterQueue(str(tmp_path / "dlq.db"))
    monkeypatch.chdir(tmp_path)

    for unsafe_path in ("../outside.json", str(tmp_path / "absolute.json"), "subdir/export.json"):
        with pytest.raises(ValueError, match="filename in the current directory"):
            dlq.export_to_json(unsafe_path)

    existing = tmp_path / "existing.json"
    existing.write_text("keep this file", encoding="utf-8")
    with pytest.raises(FileExistsError):
        dlq.export_to_json(existing.name)
    assert existing.read_text(encoding="utf-8") == "keep this file"


def test_export_creates_a_new_file_in_current_directory(tmp_path: Path, monkeypatch) -> None:
    dlq = DeadLetterQueue(str(tmp_path / "dlq.db"))
    dlq.log_rejection(_result("private@example.com", "PII"))
    monkeypatch.chdir(tmp_path)

    assert dlq.export_to_json("export.json") == 1
    exported = (tmp_path / "export.json").read_text(encoding="utf-8")
    assert "[REDACTED]" in exported
    assert "private@example.com" not in exported


def test_initialization_redacts_existing_plaintext_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy-dlq.db"
    conn = sqlite3.connect(db_path)
    conn.execute("""CREATE TABLE rejected_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            original_text TEXT NOT NULL,
            processed_text TEXT,
            reason_code TEXT NOT NULL,
            reason_detail TEXT,
            metadata TEXT,
            text_length INTEGER,
            pii_masked_count INTEGER,
            entropy REAL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        )""")
    conn.execute(
        """INSERT INTO rejected_chunks (
            timestamp, original_text, processed_text, reason_code, reason_detail,
            metadata, text_length, pii_masked_count, entropy
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "2026-01-01T00:00:00",
            "legacy-secret@example.com",
            "masked-secret",
            "PII",
            "private reason details",
            '{"private":"legacy-secret@example.com"}',
            25,
            1,
            3.5,
        ),
    )
    conn.commit()
    conn.close()

    dlq = DeadLetterQueue(str(db_path))
    rows = dlq.get_recent_rejections(limit=10)

    assert len(rows) == 1
    assert rows[0]["reason_code"] == "PII"
    assert rows[0]["original_text"] == "[REDACTED]"
    assert rows[0]["processed_text"] is None
    assert rows[0]["reason_detail"] is None
    assert rows[0]["metadata"] == "{}"
    assert rows[0]["text_length"] is None
    assert rows[0]["pii_masked_count"] == 0
    assert rows[0]["entropy"] is None
