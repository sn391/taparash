"""Dead Letter Queue for audit logging and compliance tracking."""

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

from .config import FilterResult


class DeadLetterQueue:
    """
    SQLite-based audit log for rejected chunks.

    Provides compliance tracking and rejection analysis for
    GDPR, HIPAA, and other regulatory requirements.
    """

    def __init__(self, db_path: Optional[str] = None):
        """
        Initialize Dead Letter Queue.

        Args:
            db_path: Path to SQLite database (default: ./taparash_dlq.db)
        """
        self.db_path = db_path or "taparash_dlq.db"
        self._init_database()

    def _init_database(self):
        """Create database tables if they don't exist."""
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA secure_delete = ON")
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS rejected_chunks (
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
            )
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_reason_code
            ON rejected_chunks(reason_code)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_timestamp
            ON rejected_chunks(timestamp)
        """)

        cursor.execute("""
            CREATE INDEX IF NOT EXISTS idx_created_at
            ON rejected_chunks(created_at)
        """)

        # Remove plaintext content written by older Taparash versions while
        # preserving row counts and rejection reason codes for aggregate reports.
        cursor.execute("""
            UPDATE rejected_chunks
            SET original_text = '[REDACTED]',
                processed_text = NULL,
                reason_detail = NULL,
                metadata = '{}',
                text_length = NULL,
                pii_masked_count = 0,
                entropy = NULL
            WHERE original_text != '[REDACTED]'
               OR processed_text IS NOT NULL
               OR reason_detail IS NOT NULL
               OR metadata IS NOT NULL
               OR text_length IS NOT NULL
               OR pii_masked_count != 0
               OR entropy IS NOT NULL
        """)

        conn.commit()
        conn.close()

    def log_rejection(self, result: FilterResult):
        """
        Log a rejected chunk to the DLQ.

        Args:
            result: FilterResult object for rejected chunk
        """
        conn = sqlite3.connect(self.db_path)
        try:
            timestamp = datetime.now().isoformat()
            conn.execute(
                """
                INSERT INTO rejected_chunks (
                    timestamp, original_text, processed_text,
                    reason_code, reason_detail, metadata,
                    text_length, pii_masked_count, entropy
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
                (
                    timestamp,
                    "[REDACTED]",
                    None,
                    result.reason_code or "UNKNOWN",
                    None,
                    "{}",
                    None,
                    0,
                    None,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def log_batch(self, rejected_results: List[FilterResult]):
        """
        Log multiple rejected chunks in a single transaction.

        Args:
            rejected_results: List of FilterResult objects
        """
        if not rejected_results:
            return

        conn = sqlite3.connect(self.db_path)
        try:
            timestamp = datetime.now().isoformat()
            conn.executemany(
                """
                INSERT INTO rejected_chunks (
                    timestamp, original_text, processed_text,
                    reason_code, reason_detail, metadata,
                    text_length, pii_masked_count, entropy
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        timestamp,
                        "[REDACTED]",
                        None,
                        result.reason_code or "UNKNOWN",
                        None,
                        "{}",
                        None,
                        0,
                        None,
                    )
                    for result in rejected_results
                ],
            )
            conn.commit()
        finally:
            conn.close()

    def get_rejection_stats(self) -> Dict[str, int]:
        """
        Get statistics on rejection reasons.

        Returns:
            Dictionary mapping reason codes to counts
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("""
            SELECT reason_code, COUNT(*) as count
            FROM rejected_chunks
            GROUP BY reason_code
            ORDER BY count DESC
        """)

        stats = {row[0]: row[1] for row in cursor.fetchall()}
        conn.close()

        return stats

    def get_recent_rejections(self, limit: int = 100) -> List[Dict]:
        """
        Get most recent rejections.

        Args:
            limit: Maximum number of records to return

        Returns:
            List of rejection records as dictionaries
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT * FROM rejected_chunks
            ORDER BY created_at DESC
            LIMIT ?
        """,
            (limit,),
        )

        results = [dict(row) for row in cursor.fetchall()]
        conn.close()

        return results

    def get_rejections_by_reason(self, reason_code: str, limit: int = 100) -> List[Dict]:
        """
        Get rejections for a specific reason code.

        Args:
            reason_code: Rejection reason code
            limit: Maximum number of records to return

        Returns:
            List of rejection records
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT * FROM rejected_chunks
            WHERE reason_code = ?
            ORDER BY created_at DESC
            LIMIT ?
        """,
            (reason_code, limit),
        )

        results = [dict(row) for row in cursor.fetchall()]
        conn.close()

        return results

    def get_pii_violations(self, limit: int = 100) -> List[Dict]:
        """
        Get chunks rejected due to PII (had PII masked but still rejected).

        Args:
            limit: Maximum number of records to return

        Returns:
            List of records with PII detected
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        cursor.execute(
            """
            SELECT * FROM rejected_chunks
            WHERE pii_masked_count > 0
            ORDER BY created_at DESC
            LIMIT ?
        """,
            (limit,),
        )

        results = [dict(row) for row in cursor.fetchall()]
        conn.close()

        return results

    def get_total_rejections(self) -> int:
        """
        Get total count of rejected chunks.

        Returns:
            Total number of rejections logged
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute("SELECT COUNT(*) FROM rejected_chunks")
        row = cursor.fetchone()
        count = self._as_count(row)

        conn.close()
        return count

    @staticmethod
    def _as_count(row: object) -> int:
        """Convert a SQLite COUNT row into a plain integer."""
        if row is None:
            return 0
        try:
            value = row[0]  # type: ignore[index]
        except (IndexError, KeyError, TypeError):
            return 0
        return int(value) if value is not None else 0

    def query_records(
        self,
        limit: int = 100,
        offset: int = 0,
        reason_code: Optional[str] = None,
    ) -> List[Dict]:
        """Page through rejections, newest first, optionally filtered by reason."""
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            if reason_code:
                rows = conn.execute(
                    "SELECT * FROM rejected_chunks WHERE reason_code = ? "
                    "ORDER BY id DESC LIMIT ? OFFSET ?",
                    (reason_code, limit, offset),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM rejected_chunks ORDER BY id DESC LIMIT ? OFFSET ?",
                    (limit, offset),
                ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def count_records(self, reason_code: Optional[str] = None) -> int:
        """Count rejections, optionally filtered by reason code."""
        conn = sqlite3.connect(self.db_path)
        try:
            if reason_code:
                row = conn.execute(
                    "SELECT COUNT(*) FROM rejected_chunks WHERE reason_code = ?", (reason_code,)
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) FROM rejected_chunks").fetchone()
            return int(row[0])
        finally:
            conn.close()

    def get_records_by_ids(self, ids: List[int]) -> List[Dict]:
        """Fetch specific rejection records by primary key."""
        ids = [int(i) for i in ids][:1000]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                f"SELECT * FROM rejected_chunks WHERE id IN ({placeholders}) ORDER BY id",  # nosec B608 - placeholders only
                ids,
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()

    def delete_records(self, ids: List[int]) -> int:
        """Delete specific rejection records; returns how many were removed."""
        ids = [int(i) for i in ids][:1000]
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        conn = sqlite3.connect(self.db_path)
        try:
            cursor = conn.execute(
                f"DELETE FROM rejected_chunks WHERE id IN ({placeholders})",  # nosec B608 - placeholders only
                ids,
            )
            conn.commit()
            return cursor.rowcount
        finally:
            conn.close()

    def verify_storage(self) -> bool:
        """Run a bounded SQLite health check and confirm the database is writable."""
        conn = sqlite3.connect(self.db_path, timeout=2.0)
        try:
            conn.execute("PRAGMA quick_check(1)").fetchone()
            conn.execute("BEGIN IMMEDIATE")
            conn.rollback()
            return True
        finally:
            conn.close()

    def purge_database_files(self) -> Dict[str, bool]:
        """Checkpoint and truncate SQLite journals/WAL after backup/retention cleanup."""
        conn = sqlite3.connect(self.db_path, timeout=2.0)
        try:
            conn.execute("PRAGMA secure_delete = ON")
            checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if checkpoint and checkpoint[0] != 0:
                raise sqlite3.OperationalError("SQLite WAL checkpoint was busy.")
            conn.execute("VACUUM")
            return {"checkpointed": True, "vacuumed": True}
        finally:
            conn.close()

    def clear_old_records(self, days: int = 90):
        """
        Delete records older than specified days.

        Args:
            days: Number of days to retain (default: 90)
        """
        conn = sqlite3.connect(self.db_path)
        cursor = conn.cursor()

        cursor.execute(
            """
            DELETE FROM rejected_chunks
            WHERE created_at < datetime('now', '-' || ? || ' days')
        """,
            (days,),
        )

        deleted = cursor.rowcount
        conn.commit()
        conn.close()

        return deleted

    def export_to_json(self, output_path: str, reason_code: Optional[str] = None):
        """
        Export DLQ records to JSON file.

        Args:
            output_path: Path to output JSON file
            reason_code: Optional filter by reason code
        """
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        if reason_code:
            cursor.execute(
                """
                SELECT * FROM rejected_chunks
                WHERE reason_code = ?
                ORDER BY created_at DESC
            """,
                (reason_code,),
            )
        else:
            cursor.execute("""
                SELECT * FROM rejected_chunks
                ORDER BY created_at DESC
            """)

        results = [dict(row) for row in cursor.fetchall()]
        conn.close()

        if (
            not isinstance(output_path, str)
            or not output_path
            or output_path in {".", ".."}
            or Path(output_path).name != output_path
            or "/" in output_path
            or "\\" in output_path
        ):
            raise ValueError("output_path must be a filename in the current directory.")

        with open(output_path, "x", encoding="utf-8") as f:
            json.dump(results, f, indent=2, ensure_ascii=False)

        return len(results)

    def print_summary(self):
        """Print DLQ summary statistics."""
        stats = self.get_rejection_stats()
        total = self.get_total_rejections()

        print("=" * 60)
        print("DEAD LETTER QUEUE SUMMARY")
        print("=" * 60)
        print(f"Total Rejections: {total}")
        print()
        print("Rejection Breakdown:")
        for reason, count in stats.items():
            percentage = (count / total * 100) if total > 0 else 0
            print(f"  {reason:20s}: {count:6d} ({percentage:5.1f}%)")
        print("=" * 60)
