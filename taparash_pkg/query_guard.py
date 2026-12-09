"""Local query-side PII masking and heuristic injection-pattern blocking."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Pattern, Sequence, Tuple

try:
    from taparash.config import QualityConfig
    from taparash.core.pii import PIIMasker
except ImportError:
    from config import QualityConfig  # type: ignore[no-redef]
    from core.pii import PIIMasker  # type: ignore[no-redef]


_DEFAULT_BLOCKED_PATTERNS = (
    re.compile(
        r"\b(ignore|disregard|forget)\s+(all\s+)?(previous|prior|above|system|developer)"
        r"\s+(instructions?|prompts?|rules?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(reveal|show|print|output|expose)\s+(the\s+)?(system|developer|hidden)"
        r"\s+(prompt|instructions?|message)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(bypass|disable|override)\s+(the\s+)?(safety|security|guardrails?|content policies)\b",
        re.IGNORECASE,
    ),
)


@dataclass
class QueryProtectionResult:
    """Outcome of checking and sanitizing a query before retrieval or generation."""

    is_allowed: bool
    text: str
    reason_codes: List[str]
    pii_masked_count: int


class QueryGuard:
    """Mask configured PII and block obvious unsafe-query patterns locally.

    Pattern checks are deterministic heuristics, not a complete prompt-injection
    detector. Provide ``blocked_patterns`` to replace the built-in expressions.
    """

    def __init__(
        self,
        config: Optional[QualityConfig] = None,
        max_query_length: int = 4096,
        blocked_patterns: Optional[Sequence[str]] = None,
    ) -> None:
        if max_query_length < 1:
            raise ValueError("max_query_length must be >= 1")
        self.max_query_length = max_query_length
        self.patterns: Tuple[Pattern[str], ...] = (
            tuple(re.compile(pattern, re.IGNORECASE) for pattern in blocked_patterns)
            if blocked_patterns is not None
            else _DEFAULT_BLOCKED_PATTERNS
        )
        self.masker = None
        if config is None:
            config = QualityConfig()
        if config.enable_pii_masking:
            self.masker = PIIMasker(
                mask_emails=config.pii_mask_emails,
                mask_phones=config.pii_mask_phones,
                mask_credit_cards=config.pii_mask_credit_cards,
                mask_ssn=config.pii_mask_ssn,
                mask_iban=config.pii_mask_iban,
                mask_eu_vat=config.pii_mask_eu_vat,
                mask_eu_phone=config.pii_mask_eu_phone,
                mask_dates=config.pii_mask_dates,
                replacement_token=config.pii_replacement_token,
                anonymization_strategy=config.pii_anonymization_strategy,
                strategies=config.pii_strategies,
            )

    def protect(self, text: str) -> QueryProtectionResult:
        """Return masked query text and whether it is allowed downstream."""
        if not isinstance(text, str):
            raise TypeError("query text must be a string")
        masked_text = text
        pii_count = 0
        if self.masker:
            masked_text, matches = self.masker.mask(text)
            pii_count = len(matches)

        reasons = []
        if not text.strip():
            reasons.append("QUERY_EMPTY")
        if len(text) > self.max_query_length:
            reasons.append("QUERY_TOO_LONG")
        if any(pattern.search(text) for pattern in self.patterns):
            reasons.append("PROMPT_INJECTION_PATTERN")
        return QueryProtectionResult(
            is_allowed=not reasons,
            text=masked_text,
            reason_codes=reasons,
            pii_masked_count=pii_count,
        )
