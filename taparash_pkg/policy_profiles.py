"""Reusable policy presets for common Taparash ingestion scenarios."""

from __future__ import annotations

from dataclasses import replace
from typing import Dict, List, Optional

try:
    from taparash.config import QualityConfig
except ImportError:
    from config import QualityConfig  # type: ignore[no-redef]


_PROFILES = {
    "gdpr-rag": {
        "name": "GDPR-oriented RAG",
        "description": "PII masking, European identifiers, deduplication, and quality checks.",
        "overrides": {
            "enable_pii_masking": True,
            "pii_mask_emails": True,
            "pii_mask_phones": True,
            "pii_mask_credit_cards": True,
            "pii_mask_ssn": True,
            "pii_mask_iban": True,
            "pii_mask_eu_vat": True,
            "pii_mask_eu_phone": True,
            "enable_entropy_check": True,
            "enable_exact_dedup": True,
            "enable_fuzzy_dedup": True,
            "enable_heuristic_quality": True,
            "heuristic_max_symbol_density": 0.075,
        },
    },
    "healthcare": {
        "name": "Healthcare",
        "description": "Broad PII masking including dates, with deduplication and quality checks.",
        "overrides": {
            "enable_pii_masking": True,
            "pii_mask_emails": True,
            "pii_mask_phones": True,
            "pii_mask_credit_cards": True,
            "pii_mask_ssn": True,
            "pii_mask_iban": True,
            "pii_mask_eu_vat": True,
            "pii_mask_eu_phone": True,
            "pii_mask_dates": True,
            "enable_entropy_check": True,
            "enable_exact_dedup": True,
            "enable_fuzzy_dedup": True,
            "enable_heuristic_quality": True,
        },
    },
    "strict-enterprise": {
        "name": "Strict enterprise",
        "description": "Tighter length, entropy, and similarity thresholds with broad PII masking.",
        "overrides": {
            "min_chunk_length": 30,
            "max_chunk_length": 2000,
            "entropy_threshold": 3.8,
            "dedup_threshold": 0.9,
            "enable_pii_masking": True,
            "pii_mask_emails": True,
            "pii_mask_phones": True,
            "pii_mask_credit_cards": True,
            "pii_mask_ssn": True,
            "pii_mask_iban": True,
            "pii_mask_eu_vat": True,
            "pii_mask_eu_phone": True,
            "enable_entropy_check": True,
            "enable_exact_dedup": True,
            "enable_fuzzy_dedup": True,
            "enable_heuristic_quality": True,
        },
    },
}


def list_policy_profiles() -> List[Dict[str, str]]:
    """Return policy profile IDs, display names, and short descriptions."""
    return [
        {
            "id": profile_id,
            "name": profile["name"],
            "description": profile["description"],
        }
        for profile_id, profile in _PROFILES.items()
    ]


def get_policy_profile_overrides(profile: str) -> Dict[str, object]:
    """Return a copy of the configuration overrides for a named profile."""
    try:
        return dict(_PROFILES[profile]["overrides"])
    except KeyError:
        available = ", ".join(_PROFILES)
        raise ValueError(
            f"Unknown policy profile {profile!r}. Available profiles: {available}"
        ) from None


def create_policy_config(
    profile: str,
    base_config: Optional[QualityConfig] = None,
) -> QualityConfig:
    """Create a validated config by applying a profile to an optional base config."""
    base = base_config or QualityConfig()
    return replace(base, **get_policy_profile_overrides(profile))
