"""FastAPI REST server for Taparash.

Start via CLI:
    taparash serve [--host 0.0.0.0] [--port 8000] [--config pipeline.toml]

Or programmatically:
    import uvicorn
    from taparash.server import create_app
    from taparash import QualityConfig

    app = create_app(QualityConfig(enable_dlq=False))
    uvicorn.run(app, host="0.0.0.0", port=8000)
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path
from typing import Dict, List, Optional

try:
    from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
    from pydantic import BaseModel as _BaseModel
    _FASTAPI_AVAILABLE = True
except ImportError:
    _FASTAPI_AVAILABLE = False
    FastAPI = None  # type: ignore[assignment,misc]
    HTTPException = None  # type: ignore[assignment,misc]
    WebSocket = None  # type: ignore[assignment,misc]
    WebSocketDisconnect = Exception  # type: ignore[assignment,misc]
    _BaseModel = object  # type: ignore[assignment,misc]


# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------

class FilterRequest(_BaseModel):  # type: ignore[misc]
    texts: List[str]


class DemoFilterRequest(FilterRequest):  # type: ignore[misc]
    profile: Optional[str] = None


class RejectedChunk(_BaseModel):  # type: ignore[misc]
    original_text: str
    text: str
    reason_code: Optional[str] = None
    quality_score: float
    gate_results: List[Dict[str, object]]


class QualityReport(_BaseModel):  # type: ignore[misc]
    index: int
    decision: str
    quality_score: float
    gate_results: List[Dict[str, object]]


class FilterResponse(_BaseModel):  # type: ignore[misc]
    accepted: List[str]
    rejected: List[RejectedChunk]
    total: int
    accepted_count: int
    rejected_count: int
    acceptance_rate: float
    quality_reports: List[QualityReport]


class ChunkAuditRecord(_BaseModel):  # type: ignore[misc]
    index: int
    decision: str
    reason_code: Optional[str] = None
    input_sha256: str
    processed_sha256: str
    input_characters: int
    processed_characters: int
    pii_masked_count: int
    quality_score: float
    gate_results: List[Dict[str, object]]


class DemoFilterResponse(FilterResponse):  # type: ignore[misc]
    run_id: str
    generated_at: str
    pipeline_version: str
    configuration: Dict[str, object]
    audit_records: List[ChunkAuditRecord]
    records_sha256: str


class SingleFilterRequest(_BaseModel):  # type: ignore[misc]
    text: str


class SingleFilterResponse(_BaseModel):  # type: ignore[misc]
    text: str
    is_valid: bool
    reason_code: Optional[str] = None
    quality_score: float
    gate_results: List[Dict[str, object]]


class QueryProtectionRequest(_BaseModel):  # type: ignore[misc]
    text: str


class QueryProtectionResponse(_BaseModel):  # type: ignore[misc]
    is_allowed: bool
    text: str
    reason_codes: List[str]
    pii_masked_count: int


class MaskRequest(_BaseModel):  # type: ignore[misc]
    texts: List[str]


class MaskResponse(_BaseModel):  # type: ignore[misc]
    texts: List[str]
    pii_hits: int


class HealthResponse(_BaseModel):  # type: ignore[misc]
    status: str
    version: str


class StatsResponse(_BaseModel):  # type: ignore[misc]
    total_processed: int
    accepted: int
    rejected_length: int
    rejected_entropy: int
    rejected_exact_duplicate: int
    rejected_fuzzy_duplicate: int
    rejected_semantic_duplicate: int
    rejected_contradiction: int


# ---------------------------------------------------------------------------
# App factory
# ---------------------------------------------------------------------------

def create_app(config=None) -> "FastAPI":
    """Create and return a configured FastAPI application.

    Args:
        config: ``QualityConfig`` to use for all requests.
                Defaults to ``QualityConfig(enable_dlq=False)``.

    Returns:
        A ``FastAPI`` application instance.

    Raises:
        ImportError: If ``fastapi`` is not installed.
    """
    if not _FASTAPI_AVAILABLE:
        raise ImportError(
            "FastAPI is required to run the REST server. "
            "Install it with: pip install taparash[api]"
        )

    try:
        from taparash.config import DocumentChunk, QualityConfig
        from taparash.policy_profiles import create_policy_config, list_policy_profiles
        from taparash.pipeline import TaparashFilter
        from taparash.core.pii import PIIMasker
        from taparash.query_guard import QueryGuard
        try:
            __version__ = package_version("taparash")
        except PackageNotFoundError:
            __version__ = "unknown"
    except ImportError:
        from config import DocumentChunk, QualityConfig  # type: ignore[no-redef]
        from policy_profiles import create_policy_config, list_policy_profiles  # type: ignore[no-redef]
        from pipeline import TaparashFilter  # type: ignore[no-redef]
        from core.pii import PIIMasker  # type: ignore[no-redef]
        from query_guard import QueryGuard  # type: ignore[no-redef]
        __version__ = "0.5.1"

    _config = config or QualityConfig(enable_dlq=False)
    _filter = TaparashFilter(_config)
    _masker = PIIMasker(
        mask_emails=_config.pii_mask_emails,
        mask_phones=_config.pii_mask_phones,
        mask_credit_cards=_config.pii_mask_credit_cards,
        mask_ssn=_config.pii_mask_ssn,
        mask_iban=_config.pii_mask_iban,
        mask_eu_vat=_config.pii_mask_eu_vat,
        mask_eu_phone=_config.pii_mask_eu_phone,
        replacement_token=_config.pii_replacement_token,
    )
    _query_guard = QueryGuard(_config)

    app = FastAPI(
        title="Taparash API",
        description=(
            "Zero-LLM data quality & compliance gateway for RAG systems. "
            "Offline PII masking, deduplication, entropy filtering, and query protection."
        ),
        version=__version__,
    )

    # ---- Web dashboard -----------------------------------------------------
    try:
        from fastapi.responses import RedirectResponse
        from fastapi.staticfiles import StaticFiles

        dashboard_dir = Path(__file__).resolve().parent / "dashboard"

        if dashboard_dir.is_dir():
            @app.get("/dashboard", include_in_schema=False)
            async def dashboard_redirect():
                return RedirectResponse(url="/dashboard/")

            app.mount(
                "/dashboard",
                StaticFiles(directory=str(dashboard_dir), html=True),
                name="dashboard",
            )
    except ImportError:
        pass

    # ---- Prometheus /metrics -----------------------------------------------
    try:
        from prometheus_client import CollectorRegistry, generate_latest, CONTENT_TYPE_LATEST
        from taparash.metrics_exporter import TaparashCollector
        from fastapi import Response as _Response

        _prom_registry = CollectorRegistry()
        TaparashCollector(_filter, registry=_prom_registry)

        @app.get("/metrics", include_in_schema=False, tags=["meta"])
        async def prometheus_metrics():
            """Prometheus text-format metrics — scrape with ``prometheus.yml``."""
            return _Response(
                content=generate_latest(_prom_registry),
                media_type=CONTENT_TYPE_LATEST,
            )

    except ImportError:

        @app.get("/metrics", include_in_schema=False, tags=["meta"])
        async def prometheus_metrics_unavailable():  # type: ignore[misc]
            from fastapi import Response as _Response
            return _Response(
                content="# prometheus-client not installed: pip install taparash[metrics]\n",
                media_type="text/plain",
                status_code=503,
            )

    # ---- Health / meta -----------------------------------------------------

    @app.get("/health", response_model=HealthResponse, tags=["meta"])
    async def health():
        """Liveness probe — always returns 200 when the server is up."""
        return HealthResponse(status="ok", version=__version__)

    @app.get("/policy-profiles", tags=["meta"])
    async def policy_profiles():
        """List built-in policy presets available to the demo and CLI."""
        return {"profiles": list_policy_profiles()}

    @app.get("/stats", response_model=StatsResponse, tags=["meta"])
    async def stats():
        """Cumulative pipeline statistics since server start."""
        s = _filter.stats
        return StatsResponse(
            total_processed=s["total_processed"],
            accepted=s["accepted"],
            rejected_length=s["rejected_length"],
            rejected_entropy=s["rejected_entropy"],
            rejected_exact_duplicate=s["rejected_exact_duplicate"],
            rejected_fuzzy_duplicate=s["rejected_fuzzy_duplicate"],
            rejected_semantic_duplicate=s["rejected_semantic_duplicate"],
            rejected_contradiction=s["rejected_contradiction"],
        )

    # ---- Filter endpoints --------------------------------------------------

    @app.post("/filter", response_model=FilterResponse, tags=["filter"])
    async def filter_batch(req: FilterRequest):
        """Filter a batch of text chunks through all quality gates.

        Accepted chunks are returned with PII masked (if enabled).
        Rejected chunks include the rejection reason code.
        """
        indexed_texts = [
            DocumentChunk(text=text, metadata={"quality_index": index})
            for index, text in enumerate(req.texts)
        ]
        result = await _filter.aprocess_batch(indexed_texts)
        all_results = result.accepted + result.rejected
        quality_reports = sorted(
            (
                QualityReport(
                    index=int(item.source_metadata["quality_index"]) + 1,
                    decision="accepted" if item.is_valid else "rejected",
                    quality_score=float(item.metadata["quality_score"]),
                    gate_results=item.metadata["gate_results"],
                )
                for item in all_results
            ),
            key=lambda report: report.index,
        )
        return FilterResponse(
            accepted=[r.text for r in result.accepted],
            rejected=[
                RejectedChunk(
                    original_text=r.original_text,
                    text=r.text,
                    reason_code=r.reason_code,
                    quality_score=float(r.metadata["quality_score"]),
                    gate_results=r.metadata["gate_results"],
                )
                for r in result.rejected
            ],
            total=result.total,
            accepted_count=len(result.accepted),
            rejected_count=len(result.rejected),
            acceptance_rate=result.acceptance_rate,
            quality_reports=quality_reports,
        )

    @app.post("/filter/demo", response_model=DemoFilterResponse, tags=["filter"])
    async def filter_demo(req: DemoFilterRequest):
        """Filter a demo batch with fresh dedup state and return a PII-safe audit."""
        demo_config = replace(_config, enable_dlq=False, metrics_callback=None)
        if req.profile:
            try:
                demo_config = create_policy_config(req.profile, demo_config)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        demo_filter = TaparashFilter(demo_config)
        indexed_texts = [
            DocumentChunk(text=text, metadata={"audit_index": index})
            for index, text in enumerate(req.texts)
        ]
        result = await demo_filter.aprocess_batch(indexed_texts)
        result_by_index = {
            int(item.source_metadata["audit_index"]): item
            for item in result.accepted + result.rejected
        }
        audit_records = []
        audit_payload_records = []
        for index, original_text in enumerate(req.texts):
            item = result_by_index[index]
            record = {
                "index": index + 1,
                "decision": "accepted" if item.is_valid else "rejected",
                "reason_code": item.reason_code,
                "input_sha256": hashlib.sha256(original_text.encode("utf-8")).hexdigest(),
                "processed_sha256": hashlib.sha256(item.text.encode("utf-8")).hexdigest(),
                "input_characters": len(original_text),
                "processed_characters": len(item.text),
                "pii_masked_count": int(item.metadata.get("pii_masked_count", 0) or 0),
                "quality_score": float(item.metadata["quality_score"]),
                "gate_results": item.metadata["gate_results"],
            }
            audit_payload_records.append(record)
            audit_records.append(ChunkAuditRecord(**record))
        audit_payload = json.dumps(
            audit_payload_records,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        generated_at = datetime.now(timezone.utc).isoformat()
        return DemoFilterResponse(
            accepted=[r.text for r in result.accepted],
            rejected=[
                RejectedChunk(
                    original_text=r.original_text,
                    text=r.text,
                    reason_code=r.reason_code,
                    quality_score=float(r.metadata["quality_score"]),
                    gate_results=r.metadata["gate_results"],
                )
                for r in result.rejected
            ],
            total=result.total,
            accepted_count=len(result.accepted),
            rejected_count=len(result.rejected),
            acceptance_rate=result.acceptance_rate,
            run_id=str(uuid.uuid4()),
            generated_at=generated_at,
            pipeline_version=__version__,
            configuration={
                "policy_profile": req.profile or "server-config",
                "min_chunk_length": demo_config.min_chunk_length,
                "max_chunk_length": demo_config.max_chunk_length,
                "entropy_check": demo_config.enable_entropy_check,
                "pii_masking": demo_config.enable_pii_masking,
                "exact_dedup": demo_config.enable_exact_dedup,
                "fuzzy_dedup": demo_config.enable_fuzzy_dedup,
                "semantic_dedup": demo_config.enable_semantic_dedup,
                "heuristic_quality": demo_config.enable_heuristic_quality,
                "language_filter": demo_config.enable_language_filter,
            },
            audit_records=audit_records,
            quality_reports=[
                QualityReport(
                    index=record.index,
                    decision=record.decision,
                    quality_score=record.quality_score,
                    gate_results=record.gate_results,
                )
                for record in audit_records
            ],
            records_sha256=hashlib.sha256(audit_payload).hexdigest(),
        )

    @app.websocket("/ingest/stream")
    async def stream_ingestion(websocket: WebSocket):
        """Filter incoming chunk events and return each decision as it completes."""
        await websocket.accept()
        profile = websocket.query_params.get("profile")
        stream_config = replace(_config, enable_dlq=False, metrics_callback=None)
        if profile:
            try:
                stream_config = create_policy_config(profile, stream_config)
            except ValueError as exc:
                await websocket.send_json({"type": "error", "detail": str(exc)})
                await websocket.close(code=1008)
                return

        stream_filter = TaparashFilter(stream_config)
        run_id = str(uuid.uuid4())
        total = accepted = rejected = 0
        await websocket.send_json({
            "type": "started",
            "run_id": run_id,
            "profile": profile or "server-config",
        })

        try:
            while True:
                raw_message = await websocket.receive_text()
                try:
                    message = json.loads(raw_message)
                except json.JSONDecodeError:
                    await websocket.send_json({
                        "type": "error",
                        "detail": "Each stream message must contain valid JSON.",
                    })
                    continue
                if not isinstance(message, dict):
                    await websocket.send_json({
                        "type": "error",
                        "detail": "Each stream message must be a JSON object.",
                    })
                    continue
                if message.get("type") == "finish":
                    await websocket.send_json({
                        "type": "summary",
                        "run_id": run_id,
                        "total": total,
                        "accepted_count": accepted,
                        "rejected_count": rejected,
                    })
                    break
                if message.get("type") != "chunk" or not isinstance(message.get("text"), str):
                    await websocket.send_json({
                        "type": "error",
                        "detail": "Send {type: 'chunk', text: '...'} or {type: 'finish'}.",
                    })
                    continue

                text = message["text"]
                result = await stream_filter.aprocess_single(text)
                total += 1
                if result.is_valid:
                    accepted += 1
                else:
                    rejected += 1
                await websocket.send_json({
                    "type": "chunk_result",
                    "index": total,
                    "decision": "accepted" if result.is_valid else "rejected",
                    "text": result.text,
                    "reason_code": result.reason_code,
                    "pii_masked_count": int(result.metadata.get("pii_masked_count", 0) or 0),
                    "quality_score": float(result.metadata["quality_score"]),
                    "gate_results": result.metadata["gate_results"],
                    "accepted_count": accepted,
                    "rejected_count": rejected,
                })
        except WebSocketDisconnect:
            return

    @app.post("/filter/single", response_model=SingleFilterResponse, tags=["filter"])
    async def filter_single(req: SingleFilterRequest):
        """Filter a single text chunk through all quality gates."""
        result = await _filter.aprocess_single(req.text)
        return SingleFilterResponse(
            text=result.text,
            is_valid=result.is_valid,
            reason_code=result.reason_code,
            quality_score=float(result.metadata["quality_score"]),
            gate_results=result.metadata["gate_results"],
        )

    # ---- PII masking -------------------------------------------------------

    @app.post("/mask", response_model=MaskResponse, tags=["pii"])
    async def mask(req: MaskRequest):
        """Apply PII masking only — no dedup, entropy, or length filtering."""
        masked_texts = []
        total_hits = 0
        for text in req.texts:
            masked, matches = _masker.mask(text)
            masked_texts.append(masked)
            total_hits += len(matches)
        return MaskResponse(texts=masked_texts, pii_hits=total_hits)

    @app.post("/query/protect", response_model=QueryProtectionResponse, tags=["query"])
    async def protect_query(req: QueryProtectionRequest):
        """Mask PII and block obvious unsafe-query patterns before retrieval."""
        result = _query_guard.protect(req.text)
        return QueryProtectionResponse(
            is_allowed=result.is_allowed,
            text=result.text,
            reason_codes=result.reason_codes,
            pii_masked_count=result.pii_masked_count,
        )

    return app


# ---------------------------------------------------------------------------
# Default app instance  (used by: uvicorn taparash.server:app)
# ---------------------------------------------------------------------------

def _build_default_app() -> "FastAPI":
    config_path = os.environ.get("TAPARASH_CONFIG")
    if config_path:
        try:
            from taparash.config_io import load_config
            config = load_config(config_path)
        except Exception:
            from taparash.config import QualityConfig
            config = QualityConfig(enable_dlq=False)
    else:
        try:
            from taparash.config import QualityConfig
        except ImportError:
            from config import QualityConfig  # type: ignore[no-redef]
        config = QualityConfig(enable_dlq=False)
    return create_app(config)


if _FASTAPI_AVAILABLE:
    app = _build_default_app()
