"""Main processing pipeline for Taparash filtering."""

import asyncio
import functools
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock
from typing import Dict, List, Optional, Tuple, Union

from .config import BatchResult, DocumentChunk, FilterResult, QualityConfig
from .core.deduplication import ExactDeduplicator, MinHashDeduplicator
from .core.entropy import is_gibberish, shannon_entropy
from .core.langid import LanguageFilter
from .core.pii import PIIMasker
from .core.quality import HeuristicQualityFilter
from .dlq import DeadLetterQueue
from .gates import Gate, run_gate, validate_gate
from .metrics import PipelineMetrics

# Optional: Import semantic deduplication (requires sentence-transformers)
try:
    from .engines.embeddings import LocalEmbedder, SemanticDeduplicator

    SEMANTIC_AVAILABLE = True
except ImportError:
    SEMANTIC_AVAILABLE = False
    LocalEmbedder = None
    SemanticDeduplicator = None

# Optional: Import NLI for contradiction detection (requires sentence-transformers)
try:
    from .engines.nli import ContradictionDetector, LocalNLI

    NLI_AVAILABLE = True
except ImportError:
    NLI_AVAILABLE = False
    LocalNLI = None
    ContradictionDetector = None


class TaparashFilter:
    """
    Main Taparash filtering pipeline.

    100% offline operation with zero external API calls.
    Processes text chunks through multiple quality gates:
    1. Length validation
    2. PII masking
    3. Entropy check (gibberish detection)
    4. Exact deduplication (SHA-256)
    5. Fuzzy deduplication (MinHash)
    6. Semantic deduplication (optional, requires local model)
    7. Contradiction detection (optional, requires NLI model)
    """

    def __init__(self, config: Optional[QualityConfig] = None, backend=None, gates=None):
        """
        Initialize Taparash filter with configuration.

        Args:
            config: Quality configuration (uses defaults if None)
            backend: Optional distributed backend (e.g. RayBackend).  When
                     provided, stateless gates run on remote workers; stateful
                     gates (dedup) always run locally on the coordinator.
            gates: Optional iterable of custom gates (see ``taparash.gates``).
        """
        self.config = config or QualityConfig()
        self._backend = backend
        self._custom_gates: List[Gate] = []
        for gate in gates or ():
            self.register_gate(gate)

        # Initialize components
        self._init_pii_masker()
        self._init_heuristic_quality()
        self._init_language_filter()
        self._init_deduplicators()
        self._init_semantic_dedup()
        self._init_contradiction_detector()
        self._init_dlq()

        # Thread safety for parallel processing
        self._dedup_lock = Lock()
        self._stats_lock = Lock()

        # Statistics
        self.stats = {
            "total_processed": 0,
            "rejected_length": 0,
            "rejected_entropy": 0,
            "rejected_heuristic_quality": 0,
            "rejected_language": 0,
            "rejected_exact_duplicate": 0,
            "rejected_fuzzy_duplicate": 0,
            "rejected_semantic_duplicate": 0,
            "rejected_contradiction": 0,
            "rejected_custom": 0,
            "accepted": 0,
        }

    def register_gate(self, gate) -> None:
        """Register a custom gate (see ``taparash.gates.Gate``).

        Custom gates always run on the coordinator, after the built-in
        stateless gates.  ``pre_dedup`` gates run before deduplication so a
        chunk they reject never enters the dedup indexes; ``post_dedup`` gates
        run last.  Registering two gates with the same name is an error.
        """
        validate_gate(gate)
        if any(existing.name == gate.name for existing in self._custom_gates):
            raise ValueError(f"A gate named {gate.name!r} is already registered.")
        self._custom_gates.append(gate)

    @property
    def custom_gates(self) -> List[Gate]:
        """Registered custom gates in registration order."""
        return list(self._custom_gates)

    def _run_custom_gates(
        self,
        stage: str,
        text: str,
        original_text: str,
        pii_count: int,
        source_metadata: Optional[dict],
    ) -> Optional[FilterResult]:
        """Run custom gates of one stage; return a rejection or ``None``."""
        for gate in self._custom_gates:
            if gate.stage != stage:
                continue
            context = {
                "original_text": original_text,
                "pii_masked_count": pii_count,
                "source_metadata": dict(source_metadata or {}),
            }
            outcome = run_gate(gate, text, context)
            if outcome.passed:
                continue
            with self._stats_lock:
                self.stats["rejected_custom"] += 1
            metadata = dict(outcome.metadata)
            metadata["pii_masked_count"] = pii_count
            metadata["custom_gate"] = gate.name
            return FilterResult(
                text=text,
                original_text=original_text,
                is_valid=False,
                reason_code=outcome.reason_code,
                reason_detail=outcome.detail,
                metadata=metadata,
            )
        return None

    def _init_pii_masker(self):
        """Initialize PII masker component."""
        if self.config.enable_pii_masking:
            self.pii_masker = PIIMasker(
                mask_emails=self.config.pii_mask_emails,
                mask_phones=self.config.pii_mask_phones,
                mask_credit_cards=self.config.pii_mask_credit_cards,
                mask_ssn=self.config.pii_mask_ssn,
                mask_iban=self.config.pii_mask_iban,
                mask_eu_vat=self.config.pii_mask_eu_vat,
                mask_eu_phone=self.config.pii_mask_eu_phone,
                mask_dates=self.config.pii_mask_dates,
                replacement_token=self.config.pii_replacement_token,
                anonymization_strategy=self.config.pii_anonymization_strategy,
                strategies=self.config.pii_strategies,
                anonymization_key=self.config.pii_anonymization_key,
            )
        else:
            self.pii_masker = None

    def _init_heuristic_quality(self):
        """Initialize heuristic quality filter."""
        if self.config.enable_heuristic_quality:
            self.heuristic_quality = HeuristicQualityFilter(
                max_line_length=self.config.heuristic_max_line_length,
                max_line_length_ratio=self.config.heuristic_max_line_length_ratio,
                max_symbol_density=self.config.heuristic_max_symbol_density,
                max_word_repetition_ratio=self.config.heuristic_max_word_repetition_ratio,
            )
        else:
            self.heuristic_quality = None

    def _init_language_filter(self):
        """Initialize language identification gate."""
        if self.config.enable_language_filter:
            self.language_filter = LanguageFilter(
                allowed_languages=self.config.allowed_languages,
            )
        else:
            self.language_filter = None

    def _init_deduplicators(self):
        """Initialize deduplication components."""
        if self.config.enable_exact_dedup:
            self.exact_dedup = ExactDeduplicator()
        else:
            self.exact_dedup = None

        if self.config.enable_fuzzy_dedup:
            self.fuzzy_dedup = MinHashDeduplicator(
                num_perm=self.config.fuzzy_num_perm,
                threshold=self.config.dedup_threshold,
                shingle_size=self.config.fuzzy_shingle_size,
                use_word_shingles=self.config.use_word_shingles,
            )
        else:
            self.fuzzy_dedup = None

    def _init_semantic_dedup(self):
        """Initialize semantic deduplication component."""
        if self.config.enable_semantic_dedup:
            if not SEMANTIC_AVAILABLE:
                raise ImportError(
                    "sentence-transformers is required for semantic deduplication. "
                    "Install with: pip install sentence-transformers"
                )

            # Initialize embedder and semantic deduplicator
            embedder = LocalEmbedder(
                model_name=self.config.embeddings_model_path, cache_dir=None  # Use default cache
            )
            self.semantic_dedup = SemanticDeduplicator(
                embedder=embedder,
                threshold=self.config.semantic_threshold,
                store_texts=False,  # Don't store texts for memory efficiency
            )
        else:
            self.semantic_dedup = None

    def _init_contradiction_detector(self):
        """Initialize contradiction detector component."""
        if self.config.check_contradictions:
            if not NLI_AVAILABLE:
                raise ImportError(
                    "sentence-transformers is required for contradiction detection. "
                    "Install with: pip install sentence-transformers"
                )

            # Initialize NLI model and contradiction detector
            nli_model = LocalNLI(
                model_name=self.config.nli_model_path, cache_dir=None  # Use default cache
            )
            self.contradiction_detector = ContradictionDetector(
                nli_model=nli_model,
                threshold=self.config.contradiction_threshold,
                store_texts=True,
                max_context_size=100,  # Keep last 100 chunks for context
            )
        else:
            self.contradiction_detector = None

    def _init_dlq(self):
        """Initialize Dead Letter Queue for audit logging."""
        if self.config.enable_dlq:
            self.dlq = DeadLetterQueue(db_path=self.config.dlq_path)
        else:
            self.dlq = None

    def _emit_metrics(self, start_time: float, pii_hits: int = 0) -> None:
        """Build a PipelineMetrics snapshot from current stats and invoke the callback."""
        if self.config.metrics_callback is None:
            return
        s = self.stats
        m = PipelineMetrics(
            total=s["total_processed"],
            accepted=s["accepted"],
            rejected_length=s["rejected_length"],
            rejected_entropy=s["rejected_entropy"],
            rejected_heuristic_quality=s["rejected_heuristic_quality"],
            rejected_language=s["rejected_language"],
            rejected_exact_dup=s["rejected_exact_duplicate"],
            rejected_fuzzy_dup=s["rejected_fuzzy_duplicate"],
            rejected_semantic_dup=s["rejected_semantic_duplicate"],
            rejected_contradiction=s["rejected_contradiction"],
            rejected_custom=s["rejected_custom"],
            pii_hits=pii_hits,
            wall_time_ms=(time.perf_counter() - start_time) * 1000.0,
        )
        try:
            self.config.metrics_callback(m)
        except Exception:  # nosec B110 - intentional: bad callback must not crash pipeline
            pass

    @staticmethod
    def _normalize_input(item: "Union[str, DocumentChunk]") -> "Tuple[str, dict]":
        """Return (text, source_metadata) from a str or DocumentChunk."""
        if isinstance(item, str):
            return item, {}
        return item.text, item.metadata

    def process_single(self, text: "Union[str, DocumentChunk]") -> FilterResult:
        """
        Process a single text chunk through the filtering pipeline.

        Args:
            text: Input text string or DocumentChunk (from a connector)

        Returns:
            FilterResult with validation status and reason
        """
        start = time.perf_counter()
        raw_text, source_metadata = self._normalize_input(text)
        original_text = raw_text

        with self._stats_lock:
            self.stats["total_processed"] += 1

        # Process stateless gates
        processed_text, pii_matches, rejection = self._process_stateless_gates(
            raw_text, original_text
        )

        if rejection:
            rejection.source_metadata = source_metadata
            pii_hits = rejection.metadata.get("pii_masked_count", 0)
            self._add_quality_explanation(rejection)
            self._emit_metrics(start, pii_hits)
            return rejection

        # Process stateful gates
        result = self._process_stateful_gates(
            processed_text, original_text, pii_matches, source_metadata
        )
        result.source_metadata = source_metadata
        self._add_quality_explanation(result)
        pii_hits = result.metadata.get("pii_masked_count", 0)
        self._emit_metrics(start, pii_hits)
        return result

    def _add_quality_explanation(self, result: FilterResult) -> None:
        """Attach an explainable score for gates reached by this result."""
        gates = [
            ("length", "Length", True, ("LENGTH_TOO_SHORT", "LENGTH_TOO_LONG"), True),
            ("pii", "PII masking", self.config.enable_pii_masking, (), False),
            ("entropy", "Entropy", self.config.enable_entropy_check, ("HIGH_ENTROPY",), True),
            (
                "heuristic_quality",
                "Heuristic quality",
                self.config.enable_heuristic_quality,
                (
                    "HIGH_LINE_LENGTH_RATIO",
                    "HIGH_SYMBOL_DENSITY",
                    "HIGH_WORD_REPETITION",
                    "HIGH_CHARACTER_REPETITION",
                ),
                True,
            ),
            (
                "language",
                "Language",
                self.config.enable_language_filter,
                ("LANGUAGE_NOT_ALLOWED",),
                True,
            ),
            (
                "exact_dedup",
                "Exact deduplication",
                self.config.enable_exact_dedup,
                ("EXACT_DUPLICATE",),
                True,
            ),
            (
                "fuzzy_dedup",
                "Fuzzy deduplication",
                self.config.enable_fuzzy_dedup,
                ("FUZZY_DUPLICATE",),
                True,
            ),
            (
                "semantic_dedup",
                "Semantic deduplication",
                self.config.enable_semantic_dedup,
                ("SEMANTIC_DUPLICATE",),
                True,
            ),
            (
                "contradiction",
                "Contradiction detection",
                self.config.check_contradictions,
                ("CONTRADICTION",),
                True,
            ),
        ]
        if self._custom_gates:

            def _custom_entry(gate):
                return (
                    f"custom:{gate.name}",
                    f"Custom gate: {gate.name}",
                    True,
                    (gate.reason_code, "GATE_ERROR"),
                    True,
                )

            pre = [_custom_entry(g) for g in self._custom_gates if g.stage == "pre_dedup"]
            post = [_custom_entry(g) for g in self._custom_gates if g.stage == "post_dedup"]
            dedup_start = next(i for i, g in enumerate(gates) if g[0] == "exact_dedup")
            gates = gates[:dedup_start] + pre + gates[dedup_start:] + post
        failed_index = next(
            (
                index
                for index, (_, _, _, failure_codes, _) in enumerate(gates)
                if result.reason_code in failure_codes
            ),
            None,
        )
        pii_count = int(result.metadata.get("pii_masked_count", 0) or 0)
        evaluated = 0
        passed = 0
        explanations = []

        for index, (key, name, enabled, failure_codes, scored) in enumerate(gates):
            if not enabled:
                status = "skipped"
                detail = "Disabled by configuration."
            elif failed_index is not None and index > failed_index:
                status = "not_run"
                detail = "Not evaluated after an earlier gate rejected this chunk."
            elif index == failed_index:
                status = "fail"
                detail = result.reason_detail or result.reason_code or "Gate rejected the chunk."
            elif key == "pii":
                status = "masked" if pii_count else "pass"
                detail = (
                    f"Masked {pii_count} detected item(s)." if pii_count else "No PII detected."
                )
            elif key == "length":
                detail = (
                    f"{len(result.original_text)} characters; allowed range is "
                    f"{self.config.min_chunk_length}-{self.config.max_chunk_length}."
                )
                status = "pass"
            elif key == "entropy":
                entropy = result.metadata.get("entropy")
                detail = (
                    f"Entropy {entropy:.2f} is within threshold "
                    f"{self.config.entropy_threshold}."
                    if isinstance(entropy, (int, float))
                    else f"Within configured threshold {self.config.entropy_threshold}."
                )
                status = "pass"
            else:
                status = "pass"
                detail = "Passed."

            if enabled and scored and status in {"pass", "fail"}:
                evaluated += 1
                if status == "pass":
                    passed += 1
            explanations.append(
                {
                    "gate": key,
                    "name": name,
                    "status": status,
                    "reason_code": result.reason_code if status == "fail" else None,
                    "detail": detail,
                    "scored": bool(enabled and scored and status in {"pass", "fail"}),
                }
            )

        result.metadata["quality_score"] = round(100 * passed / evaluated, 1) if evaluated else 0.0
        result.metadata["gate_results"] = explanations

    def _process_stateless_gates(
        self, text: str, original_text: str
    ) -> Optional[Tuple[str, List, Optional[FilterResult]]]:
        """
        Process stateless gates (length, PII, entropy) that can run in parallel.

        Args:
            text: Input text
            original_text: Original unmodified text

        Returns:
            Tuple of (processed_text, pii_matches, rejection_result)
            If rejection_result is not None, the chunk was rejected
        """
        # Gate 1: Length validation
        text_length = len(text)
        if text_length < self.config.min_chunk_length:
            with self._stats_lock:
                self.stats["rejected_length"] += 1
            min_len_display: str = str(self.config.min_chunk_length)
            return (
                None,
                [],
                FilterResult(
                    text=text,
                    original_text=original_text,
                    is_valid=False,
                    reason_code="LENGTH_TOO_SHORT",
                    reason_detail=f"Length {text_length} < minimum {min_len_display}",
                    metadata={"length": text_length},
                ),
            )

        if text_length > self.config.max_chunk_length:
            with self._stats_lock:
                self.stats["rejected_length"] += 1
            max_len_display: str = str(self.config.max_chunk_length)
            return (
                None,
                [],
                FilterResult(
                    text=text,
                    original_text=original_text,
                    is_valid=False,
                    reason_code="LENGTH_TOO_LONG",
                    reason_detail=f"Length {text_length} > maximum {max_len_display}",
                    metadata={"length": text_length},
                ),
            )

        # Gate 2: PII masking
        pii_matches = []
        if self.pii_masker:
            text, pii_matches = self.pii_masker.mask(text)

        # Gate 3: Entropy check
        if self.config.enable_entropy_check:
            entropy = shannon_entropy(text)
            if is_gibberish(text, threshold=self.config.entropy_threshold):
                with self._stats_lock:
                    self.stats["rejected_entropy"] += 1
                return (
                    None,
                    [],
                    FilterResult(
                        text=text,
                        original_text=original_text,
                        is_valid=False,
                        reason_code="HIGH_ENTROPY",
                        reason_detail=f"Entropy {entropy:.2f} > threshold {self.config.entropy_threshold}",
                        metadata={"entropy": entropy, "pii_masked_count": len(pii_matches)},
                    ),
                )

        # Gate 4: Heuristic quality filter (Gopher/C4 rules)
        if self.heuristic_quality:
            quality_result = self.heuristic_quality.check(text)
            if not quality_result.passed:
                with self._stats_lock:
                    self.stats["rejected_heuristic_quality"] += 1
                return (
                    None,
                    [],
                    FilterResult(
                        text=text,
                        original_text=original_text,
                        is_valid=False,
                        reason_code=quality_result.reason_code,
                        reason_detail=quality_result.reason_detail,
                        metadata={"pii_masked_count": len(pii_matches)},
                    ),
                )

        # Gate 5: Language identification
        if self.language_filter:
            if not self.language_filter.is_allowed(text):
                detected = self.language_filter.detect(text)
                with self._stats_lock:
                    self.stats["rejected_language"] += 1
                return (
                    None,
                    [],
                    FilterResult(
                        text=text,
                        original_text=original_text,
                        is_valid=False,
                        reason_code="LANGUAGE_NOT_ALLOWED",
                        reason_detail=(
                            f"Detected language {detected!r} not in "
                            f"allowed list {self.language_filter.allowed_languages}"
                        ),
                        metadata={
                            "detected_language": detected,
                            "pii_masked_count": len(pii_matches),
                        },
                    ),
                )

        # Passed all stateless gates
        return text, pii_matches, None

    def _process_stateful_gates(
        self,
        text: str,
        original_text: str,
        pii_matches: List,
        source_metadata: Optional[dict] = None,
    ) -> FilterResult:
        """
        Process stateful gates (deduplication) that must run sequentially.

        Args:
            text: Processed text
            original_text: Original text
            pii_matches: List of PII matches from masking
            source_metadata: Connector metadata passed to custom gates

        Returns:
            FilterResult
        """
        if self._custom_gates:
            rejection = self._run_custom_gates(
                "pre_dedup", text, original_text, len(pii_matches), source_metadata
            )
            if rejection:
                return rejection

        # Gate 4: Exact deduplication
        if self.exact_dedup:
            with self._dedup_lock:
                if not self.exact_dedup.add(text):
                    self.stats["rejected_exact_duplicate"] += 1
                    return FilterResult(
                        text=text,
                        original_text=original_text,
                        is_valid=False,
                        reason_code="EXACT_DUPLICATE",
                        reason_detail="Exact duplicate detected (SHA-256 match)",
                        metadata={"pii_masked_count": len(pii_matches)},
                    )

        # Gate 5: Fuzzy deduplication
        if self.fuzzy_dedup:
            with self._dedup_lock:
                is_unique, similar_idx = self.fuzzy_dedup.add(text)
                if not is_unique:
                    self.stats["rejected_fuzzy_duplicate"] += 1
                    return FilterResult(
                        text=text,
                        original_text=original_text,
                        is_valid=False,
                        reason_code="FUZZY_DUPLICATE",
                        reason_detail=f"Near-duplicate detected (similar to index {similar_idx})",
                        metadata={
                            "similar_to_index": similar_idx,
                            "threshold": self.config.dedup_threshold,
                            "pii_masked_count": len(pii_matches),
                        },
                    )

        # Gate 6: Semantic deduplication
        if self.semantic_dedup:
            with self._dedup_lock:
                is_unique, similar_idx, similarity = self.semantic_dedup.add(text)
                if not is_unique:
                    self.stats["rejected_semantic_duplicate"] += 1
                    return FilterResult(
                        text=text,
                        original_text=original_text,
                        is_valid=False,
                        reason_code="SEMANTIC_DUPLICATE",
                        reason_detail=f"Semantically similar to index {similar_idx} (similarity: {similarity:.3f})",
                        metadata={
                            "similar_to_index": similar_idx,
                            "similarity_score": similarity,
                            "threshold": self.config.semantic_threshold,
                            "pii_masked_count": len(pii_matches),
                        },
                    )

        # Gate 7: Contradiction detection
        if self.contradiction_detector:
            with self._dedup_lock:
                is_valid, contradicting_idx, confidence = self.contradiction_detector.add(text)
                if not is_valid:
                    self.stats["rejected_contradiction"] += 1
                    return FilterResult(
                        text=text,
                        original_text=original_text,
                        is_valid=False,
                        reason_code="CONTRADICTION",
                        reason_detail=f"Contradicts text at index {contradicting_idx} (confidence: {confidence:.3f})",
                        metadata={
                            "contradicting_index": contradicting_idx,
                            "contradiction_confidence": confidence,
                            "threshold": self.config.contradiction_threshold,
                            "pii_masked_count": len(pii_matches),
                        },
                    )

        # All gates passed
        if self._custom_gates:
            rejection = self._run_custom_gates(
                "post_dedup", text, original_text, len(pii_matches), source_metadata
            )
            if rejection:
                return rejection

        with self._stats_lock:
            self.stats["accepted"] += 1
        return FilterResult(
            text=text,
            original_text=original_text,
            is_valid=True,
            reason_code=None,
            reason_detail=None,
            metadata={
                "pii_masked_count": len(pii_matches),
                "entropy": shannon_entropy(text) if self.config.enable_entropy_check else None,
            },
        )

    def process_batch(
        self,
        texts: "List[Union[str, DocumentChunk]]",
        use_parallel: bool = False,
    ) -> BatchResult:
        """
        Process a batch of text chunks with optimized batching.

        Args:
            texts: List of strings or DocumentChunks (from a connector)
            use_parallel: Enable parallel processing (default: False for compatibility)

        Returns:
            BatchResult with accepted and rejected chunks
        """
        start = time.perf_counter()
        if self._backend is not None:
            result = self._process_batch_distributed(texts)
        elif use_parallel and self.config.parallel_workers > 1:
            result = self._process_batch_parallel(texts)
        else:
            result = self._process_batch_sequential(texts)
        pii_hits = sum(
            r.metadata.get("pii_masked_count", 0) for r in result.accepted + result.rejected
        )
        self._emit_metrics(start, pii_hits)
        return result

    async def aprocess_single(self, text: "Union[str, DocumentChunk]") -> FilterResult:
        """Async variant of ``process_single`` — runs in a thread-pool executor.

        Safe to await from FastAPI handlers, async LangChain/LlamaIndex chains,
        or any other async context.  The underlying sync processing is unchanged;
        this wrapper ensures the event loop is never blocked.

        Args:
            text: Input text string or DocumentChunk.

        Returns:
            FilterResult with validation status and reason.
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self.process_single, text)

    async def aprocess_batch(
        self,
        texts: "List[Union[str, DocumentChunk]]",
        use_parallel: bool = False,
    ) -> BatchResult:
        """Async variant of ``process_batch`` — runs in a thread-pool executor.

        Safe to await from FastAPI handlers, async LangChain/LlamaIndex chains,
        or any other async context.  The underlying sync processing is unchanged;
        this wrapper ensures the event loop is never blocked.

        Args:
            texts: List of strings or DocumentChunks.
            use_parallel: Enable parallel processing (passed through to
                          ``process_batch``).

        Returns:
            BatchResult with accepted and rejected chunks.
        """
        loop = asyncio.get_running_loop()
        fn = functools.partial(self.process_batch, texts, use_parallel=use_parallel)
        return await loop.run_in_executor(None, fn)

    def _process_batch_distributed(self, texts: "List[Union[str, DocumentChunk]]") -> BatchResult:
        """
        Fan stateless gates across distributed workers; run stateful gates locally.

        Stateless gates (length, PII, entropy) run on remote workers via
        self._backend.process_stateless().  Stateful gates (deduplication,
        contradiction) always run on the coordinator to preserve a single
        shared state.  Note: deduplication is per-coordinator, not cross-
        worker; each remote shard deduplicates only within itself for the
        stateless pass.
        """
        result = BatchResult()

        with self._stats_lock:
            self.stats["total_processed"] += len(texts)

        normalised = [self._normalize_input(item) for item in texts]

        # Build a picklable config dict for remote workers (strip callbacks/locks)
        cfg_kwargs = {
            f: getattr(self.config, f)
            for f in self.config.__dataclass_fields__
            if f != "metrics_callback" and not callable(getattr(self.config, f, None))
        }
        # Disable stateful gates and DLQ on remote workers
        cfg_kwargs.update(
            {
                "enable_exact_dedup": False,
                "enable_fuzzy_dedup": False,
                "enable_semantic_dedup": False,
                "check_contradictions": False,
                "enable_dlq": False,
            }
        )

        def _stateless_fn(raw_text: str, _original: str):
            config = QualityConfig(**cfg_kwargs)
            worker = TaparashFilter(config)
            return worker._process_stateless_gates(raw_text, raw_text)

        raw_texts = [t for t, _ in normalised]
        stateless_results = self._backend.process_stateless(raw_texts, _stateless_fn)

        # Run stateful gates sequentially on the coordinator
        for (raw_text, src_meta), gate_result in zip(normalised, stateless_results):
            processed_text, pii_matches, rejection = gate_result
            if rejection:
                rejection.source_metadata = src_meta
                self._add_quality_explanation(rejection)
                result.rejected.append(rejection)
            else:
                filter_result = self._process_stateful_gates(
                    processed_text, raw_text, pii_matches, src_meta
                )
                filter_result.source_metadata = src_meta
                self._add_quality_explanation(filter_result)
                if filter_result.is_valid:
                    result.accepted.append(filter_result)
                else:
                    result.rejected.append(filter_result)

        if self.dlq and result.rejected:
            self.dlq.log_batch(result.rejected)

        return result

    def _process_batch_sequential(self, texts: "List[Union[str, DocumentChunk]]") -> BatchResult:
        """Process batch sequentially (original behavior)."""
        result = BatchResult()

        with self._stats_lock:
            self.stats["total_processed"] += len(texts)

        for item in texts:
            raw_text, source_metadata = self._normalize_input(item)
            original_text = raw_text

            # Process stateless gates
            processed_text, pii_matches, rejection = self._process_stateless_gates(
                raw_text, original_text
            )

            if rejection:
                rejection.source_metadata = source_metadata
                self._add_quality_explanation(rejection)
                result.rejected.append(rejection)
            else:
                filter_result = self._process_stateful_gates(
                    processed_text, original_text, pii_matches, source_metadata
                )
                filter_result.source_metadata = source_metadata
                self._add_quality_explanation(filter_result)
                if filter_result.is_valid:
                    result.accepted.append(filter_result)
                else:
                    result.rejected.append(filter_result)

        # Log rejected chunks to DLQ
        if self.dlq and result.rejected:
            self.dlq.log_batch(result.rejected)

        return result

    def _process_batch_parallel(self, texts: "List[Union[str, DocumentChunk]]") -> BatchResult:
        """
        Process batch with parallel workers for stateless gates.

        Stateless gates (length, PII, entropy) run in parallel.
        Stateful gates (deduplication) run sequentially with locks.
        """
        result = BatchResult()

        with self._stats_lock:
            self.stats["total_processed"] += len(texts)

        # Normalise once; keep source_metadata alongside raw text
        normalised = [self._normalize_input(item) for item in texts]

        batch_size = self.config.batch_size
        num_batches = (len(normalised) + batch_size - 1) // batch_size

        for batch_idx in range(num_batches):
            start_idx = batch_idx * batch_size
            end_idx = min(start_idx + batch_size, len(normalised))
            batch = normalised[start_idx:end_idx]

            # Process stateless gates in parallel
            stateless_results: Dict[int, tuple] = {}
            with ThreadPoolExecutor(max_workers=self.config.parallel_workers) as executor:
                futures = {
                    executor.submit(self._process_stateless_gates, raw_text, raw_text): (
                        idx,
                        raw_text,
                        src_meta,
                    )
                    for idx, (raw_text, src_meta) in enumerate(batch)
                }

                for future in as_completed(futures):
                    idx, original_text, src_meta = futures[future]
                    try:
                        stateless_results[idx] = (*future.result(), src_meta)
                    except Exception as e:
                        stateless_results[idx] = (
                            None,
                            [],
                            FilterResult(
                                text=original_text,
                                original_text=original_text,
                                is_valid=False,
                                reason_code="PROCESSING_ERROR",
                                reason_detail=f"Error during processing: {str(e)}",
                                metadata={},
                                source_metadata=src_meta,
                            ),
                            src_meta,
                        )

            # Process stateful gates sequentially in original order
            for idx in sorted(stateless_results.keys()):
                processed_text, pii_matches, rejection, src_meta = stateless_results[idx]
                if rejection:
                    rejection.source_metadata = src_meta
                    self._add_quality_explanation(rejection)
                    result.rejected.append(rejection)
                else:
                    original_text = batch[idx][0]
                    filter_result = self._process_stateful_gates(
                        processed_text, original_text, pii_matches, src_meta
                    )
                    filter_result.source_metadata = src_meta
                    self._add_quality_explanation(filter_result)
                    if filter_result.is_valid:
                        result.accepted.append(filter_result)
                    else:
                        result.rejected.append(filter_result)

        # Log rejected chunks to DLQ
        if self.dlq and result.rejected:
            self.dlq.log_batch(result.rejected)

        return result

    # ------------------------------------------------------------------
    # Deduplication state export / restore (used by persistence layers)
    # ------------------------------------------------------------------

    def enable_dedup_journal(self) -> None:
        """Start journaling newly seen exact-dedup hashes for incremental persistence."""
        with self._dedup_lock:
            if self.exact_dedup is not None and self.exact_dedup.journal is None:
                self.exact_dedup.journal = []

    def drain_dedup_increment(
        self, fuzzy_from: int = 0, semantic_from: int = 0
    ) -> Tuple[List[str], List[List[int]], list]:
        """Return (new exact hashes, new MinHash signatures, new embeddings).

        Exact hashes come from the journal (and are removed from it); the
        signature and embedding lists are append-only, so callers pass how many
        they have already persisted.
        """
        with self._dedup_lock:
            exact: List[str] = []
            if self.exact_dedup is not None and self.exact_dedup.journal:
                exact = list(self.exact_dedup.journal)
                self.exact_dedup.journal.clear()
            fuzzy = (
                [list(sig) for sig in self.fuzzy_dedup.signatures[fuzzy_from:]]
                if self.fuzzy_dedup is not None
                else []
            )
            semantic = (
                [emb.copy() for emb in self.semantic_dedup.embeddings[semantic_from:]]
                if self.semantic_dedup is not None
                else []
            )
        return exact, fuzzy, semantic

    def dedup_counts(self) -> Dict[str, int]:
        """Number of entries held by each deduplication index."""
        with self._dedup_lock:
            return {
                "exact": len(self.exact_dedup.seen_hashes) if self.exact_dedup else 0,
                "fuzzy": len(self.fuzzy_dedup.signatures) if self.fuzzy_dedup else 0,
                "semantic": len(self.semantic_dedup.embeddings) if self.semantic_dedup else 0,
            }

    def restore_dedup_state(
        self,
        exact_hashes=(),
        fuzzy_signatures=(),
        semantic_embeddings=(),
    ) -> None:
        """Load previously persisted deduplication state into this filter."""
        with self._dedup_lock:
            if self.exact_dedup is not None:
                self.exact_dedup.seen_hashes.update(exact_hashes)
            if self.fuzzy_dedup is not None:
                expected = self.fuzzy_dedup.num_perm
                for signature in fuzzy_signatures:
                    if len(signature) != expected:
                        raise ValueError(
                            f"Persisted MinHash signature has {len(signature)} permutations; "
                            f"this pipeline expects {expected}."
                        )
                    self.fuzzy_dedup.signatures.append(list(signature))
                    self.fuzzy_dedup.texts.append("")
            if self.semantic_dedup is not None:
                for embedding in semantic_embeddings:
                    self.semantic_dedup.embeddings.append(embedding)
                    if self.semantic_dedup.texts is not None:
                        self.semantic_dedup.texts.append("")

    def reset(self):
        """Reset all deduplicators and statistics."""
        if self.exact_dedup:
            self.exact_dedup.reset()

        if self.fuzzy_dedup:
            self.fuzzy_dedup.reset()

        if self.semantic_dedup:
            self.semantic_dedup.reset()

        if self.contradiction_detector:
            self.contradiction_detector.reset()

        self.stats = {
            "total_processed": 0,
            "rejected_length": 0,
            "rejected_entropy": 0,
            "rejected_heuristic_quality": 0,
            "rejected_language": 0,
            "rejected_exact_duplicate": 0,
            "rejected_fuzzy_duplicate": 0,
            "rejected_semantic_duplicate": 0,
            "rejected_contradiction": 0,
            "rejected_custom": 0,
            "accepted": 0,
        }

    def get_stats(self) -> dict:
        """
        Get current processing statistics.

        Returns:
            Dictionary of statistics
        """
        stats: Dict[str, float] = {key: float(value) for key, value in self.stats.items()}
        acceptance_rate: float
        if stats["total_processed"] > 0:
            acceptance_rate = (stats["accepted"] / stats["total_processed"]) * 100
        else:
            acceptance_rate = 0.0
        stats["acceptance_rate"] = acceptance_rate
        return stats

    def print_stats(self):
        """Print current processing statistics."""
        stats = self.get_stats()
        print("=" * 60)
        print("TAPARASH PROCESSING STATISTICS")
        print("=" * 60)
        print(f"Total Processed:       {stats['total_processed']}")
        print(f"Accepted:              {stats['accepted']} ({stats['acceptance_rate']:.1f}%)")
        print(f"Rejected:              {stats['total_processed'] - stats['accepted']}")
        print()
        print("Rejection Breakdown:")
        print(f"  - Length issues:     {stats['rejected_length']}")
        print(f"  - High entropy:      {stats['rejected_entropy']}")
        print(f"  - Heuristic quality: {stats['rejected_heuristic_quality']}")
        print(f"  - Language:          {stats['rejected_language']}")
        print(f"  - Exact duplicates:  {stats['rejected_exact_duplicate']}")
        print(f"  - Fuzzy duplicates:  {stats['rejected_fuzzy_duplicate']}")
        print(f"  - Semantic dupes:    {stats['rejected_semantic_duplicate']}")
        print(f"  - Contradictions:    {stats['rejected_contradiction']}")
        print(f"  - Custom gates:      {stats['rejected_custom']}")
        print("=" * 60)
