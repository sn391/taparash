from taparash import QualityConfig, TaparashFilter


def test_quality_score_explains_passed_and_failed_gates():
    pipeline = TaparashFilter(
        QualityConfig(
            enable_pii_masking=False,
            enable_entropy_check=False,
            enable_exact_dedup=True,
            enable_fuzzy_dedup=False,
            enable_dlq=False,
        )
    )
    text = "A stable quality-score example that passes length and exact deduplication."

    accepted = pipeline.process_single(text)
    duplicate = pipeline.process_single(text)

    assert accepted.metadata["quality_score"] == 100
    assert accepted.metadata["gate_results"][0]["status"] == "pass"
    assert accepted.metadata["gate_results"][1]["status"] == "skipped"
    assert duplicate.reason_code == "EXACT_DUPLICATE"
    assert duplicate.metadata["quality_score"] == 50
    assert duplicate.metadata["gate_results"][5]["status"] == "fail"
    assert duplicate.metadata["gate_results"][6]["status"] == "skipped"


def test_length_rejection_has_zero_score_and_stops_later_gates():
    pipeline = TaparashFilter(
        QualityConfig(
            enable_pii_masking=False,
            enable_entropy_check=False,
            enable_fuzzy_dedup=False,
            enable_dlq=False,
        )
    )

    result = pipeline.process_single("short")

    assert result.reason_code == "LENGTH_TOO_SHORT"
    assert result.metadata["quality_score"] == 0
    assert result.metadata["gate_results"][0]["status"] == "fail"
    assert result.metadata["gate_results"][5]["status"] == "not_run"
