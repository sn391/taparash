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

import asyncio
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from dataclasses import replace
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
    from pydantic import BaseModel as _BaseModel
else:
    FastAPI = Any
    HTTPException = Any
    Request = Any
    Response = Any
    WebSocket = Any
    WebSocketDisconnect = Exception
    _BaseModel = object

try:
    from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
    from pydantic import BaseModel as _BaseModel

    _FASTAPI_AVAILABLE = True
except ImportError:
    _FASTAPI_AVAILABLE = False


# ---------------------------------------------------------------------------
# Request / Response schemas
# ---------------------------------------------------------------------------


class FilterRequest(_BaseModel):
    texts: List[str]


class DemoFilterRequest(FilterRequest):
    profile: Optional[str] = None


class RejectedChunk(_BaseModel):
    original_text: str
    text: str
    reason_code: Optional[str] = None
    quality_score: float
    gate_results: List[Dict[str, object]]


class QualityReport(_BaseModel):
    index: int
    decision: str
    quality_score: float
    gate_results: List[Dict[str, object]]


class FilterResponse(_BaseModel):
    accepted: List[str]
    rejected: List[RejectedChunk]
    total: int
    accepted_count: int
    rejected_count: int
    acceptance_rate: float
    quality_reports: List[QualityReport]


class ChunkAuditRecord(_BaseModel):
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


class DemoFilterResponse(FilterResponse):
    run_id: str
    generated_at: str
    pipeline_version: str
    configuration: Dict[str, object]
    audit_records: List[ChunkAuditRecord]
    records_sha256: str


class SingleFilterRequest(_BaseModel):
    text: str


class SingleFilterResponse(_BaseModel):
    text: str
    is_valid: bool
    reason_code: Optional[str] = None
    quality_score: float
    gate_results: List[Dict[str, object]]


class QueryProtectionRequest(_BaseModel):
    text: str


class QueryProtectionResponse(_BaseModel):
    is_allowed: bool
    text: str
    reason_codes: List[str]
    pii_masked_count: int


class MaskRequest(_BaseModel):
    texts: List[str]


class MaskResponse(_BaseModel):
    texts: List[str]
    pii_hits: int


class HealthResponse(_BaseModel):
    status: str
    version: str


class ReadinessResponse(_BaseModel):
    status: str
    version: str
    checks: Dict[str, str]


class StatsResponse(_BaseModel):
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


_SESSION_MAX_AGE_SECONDS = 3600


def _token_matches(candidate: str, expected: str) -> bool:
    """Compare credentials without raising for non-ASCII client input."""
    return secrets.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _valid_origin_list(origin_header: str, request_url: Any) -> bool:
    """Check a WebSocket Origin header against the public request origin.

    Browsers send one Origin value, but treat a comma-separated or otherwise
    malformed value as invalid rather than selecting a potentially trusted
    substring. Reverse proxies that terminate TLS should forward the externally
    visible scheme and host, or clients must use bearer authentication.
    """
    if not origin_header:
        return False
    origins = [value.strip() for value in origin_header.split(",")]
    return len(origins) == 1 and _websocket_origin_matches(origins[0], request_url)


def _create_session_cookie(api_token: str) -> str:
    """Create a signed, short-lived browser session without exposing the API token."""
    issued_at = str(int(time.time()))
    payload = f"{issued_at}.{secrets.token_urlsafe(24)}"
    signature = hmac.new(api_token.encode("utf-8"), payload.encode("ascii"), hashlib.sha256)
    return f"{payload}.{signature.hexdigest()}"


def _websocket_origin_matches(origin: str, request_url: Any) -> bool:
    """Return whether a browser Origin matches the WebSocket request origin."""
    if not origin:
        return False
    try:
        parsed_origin = urlsplit(origin)
        origin_port = parsed_origin.port
        request_port = request_url.port
    except ValueError:
        return False

    request_scheme = request_url.scheme.lower()
    expected_scheme = {"ws": "http", "wss": "https"}.get(request_scheme)
    if expected_scheme is None or parsed_origin.scheme.lower() != expected_scheme:
        return False
    if (
        not parsed_origin.netloc
        or parsed_origin.username is not None
        or parsed_origin.password is not None
        or parsed_origin.path not in {"", "/"}
        or parsed_origin.query
        or parsed_origin.fragment
        or not parsed_origin.hostname
        or not request_url.hostname
    ):
        return False

    default_port = 443 if expected_scheme == "https" else 80
    return parsed_origin.hostname.lower() == request_url.hostname.lower() and (
        origin_port or default_port
    ) == (request_port or default_port)


def _valid_session_cookie(value: str, api_token: str) -> bool:
    """Validate a signed browser session and enforce its maximum age."""
    try:
        issued_at, nonce, supplied_signature = value.split(".", 2)
        issued_at_int = int(issued_at)
        if not nonce or not supplied_signature:
            return False
        now = int(time.time())
        if issued_at_int > now + 60 or now - issued_at_int > _SESSION_MAX_AGE_SECONDS:
            return False
        payload = f"{issued_at}.{nonce}"
        expected_signature = hmac.new(
            api_token.encode("utf-8"), payload.encode("ascii"), hashlib.sha256
        ).hexdigest()
        return secrets.compare_digest(supplied_signature, expected_signature)
    except (UnicodeEncodeError, ValueError):
        return False


class _RequestBodyLimitMiddleware:
    """Enforce a streamed request-body byte ceiling before FastAPI parses JSON."""

    class _BodyTooLarge(Exception):
        pass

    def __init__(self, app, max_body_bytes: int):
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        received_bytes = 0
        response_started = False

        async def send_with_tracking(message):
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        async def receive_with_limit():
            nonlocal received_bytes
            message = await receive()
            if message["type"] == "http.request":
                received_bytes += len(message.get("body", b""))
                if received_bytes > self.max_body_bytes:
                    raise self._BodyTooLarge
            return message

        try:
            content_length = next(
                (
                    value
                    for name, value in scope.get("headers", ())
                    if name.lower() == b"content-length"
                ),
                None,
            )
            if content_length is not None:
                try:
                    if int(content_length) > self.max_body_bytes:
                        raise self._BodyTooLarge
                except ValueError:
                    pass

            await self.app(scope, receive_with_limit, send_with_tracking)
        except self._BodyTooLarge:
            if response_started:
                return
            body = b'{"detail":"Request body too large."}'
            await send(
                {
                    "type": "http.response.start",
                    "status": 413,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})


def _validate_text_batch(
    texts: List[str],
    *,
    max_items: int,
    max_item_characters: int,
    max_total_characters: int,
) -> None:
    """Reject batches whose item count or total text volume exceeds policy."""
    if len(texts) > max_items:
        raise HTTPException(
            status_code=413, detail=f"Batch must contain at most {max_items} texts."
        )
    total_characters = 0
    for text in texts:
        if len(text) > max_item_characters:
            raise HTTPException(
                status_code=413, detail="A text item exceeds the maximum allowed length."
            )
        total_characters += len(text)
        if total_characters > max_total_characters:
            raise HTTPException(
                status_code=413, detail="Batch exceeds the maximum allowed text size."
            )


def create_app(config=None) -> "FastAPI":
    """Create and return a configured FastAPI application.

    Args:
        config: ``QualityConfig`` to use for all requests.
                Defaults to ``QualityConfig(enable_dlq=False)``.

    Returns:
        A ``FastAPI`` application instance.

    Raises:
        ImportError: If ``fastapi`` is not installed.
        RuntimeError: If a valid API bearer token is not configured.
    """
    if not _FASTAPI_AVAILABLE:
        raise ImportError(
            "FastAPI is required to run the REST server. "
            "Install it with: pip install taparash[api]"
        )

    api_token = os.environ.get("TAPARASH_API_TOKEN", "")
    if len(api_token) < 32:
        raise RuntimeError("TAPARASH_API_TOKEN must be configured with at least 32 characters.")

    try:
        from .config import DocumentChunk, QualityConfig
        from .core.pii import PIIMasker
        from .pipeline import TaparashFilter
        from .policy_profiles import create_policy_config, list_policy_profiles
        from .query_guard import QueryGuard

        try:
            __version__ = package_version("taparash")
        except PackageNotFoundError:
            __version__ = "unknown"
    except ImportError:
        from .policy_profiles import create_policy_config, list_policy_profiles
        from .query_guard import QueryGuard

        from .config import DocumentChunk, QualityConfig
        from .core.pii import PIIMasker
        from .pipeline import TaparashFilter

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
        mask_dates=_config.pii_mask_dates,
        anonymization_strategy=_config.pii_anonymization_strategy,
        strategies=_config.pii_strategies,
        anonymization_key=_config.pii_anonymization_key,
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
    app.state.filter = _filter
    app.add_middleware(_RequestBodyLimitMiddleware, max_body_bytes=1_048_576)

    @app.middleware("http")
    async def require_api_token(request, call_next):
        """Require bearer authentication for every HTTP route except liveness."""
        dashboard_is_static = request.method in {"GET", "HEAD"} and (
            request.url.path == "/dashboard" or request.url.path.startswith("/dashboard/")
        )
        if request.url.path not in {"/health", "/_auth/session"} and not dashboard_is_static:
            authorization = request.headers.get("authorization", "")
            bearer_token = authorization[7:] if authorization.startswith("Bearer ") else ""
            session_token = request.cookies.get("taparash_session", "")
            if not (
                _token_matches(bearer_token, api_token)
                or _valid_session_cookie(session_token, api_token)
            ):
                from fastapi.responses import JSONResponse

                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required."},
                    headers={"WWW-Authenticate": "Bearer"},
                )
        return await call_next(request)

    @app.post("/_auth/session", status_code=204, include_in_schema=False)
    async def create_auth_session(request: Request, response: Response):
        """Exchange the configured bearer token for a same-site browser session."""
        authorization = request.headers.get("authorization", "")
        bearer_token = authorization[7:] if authorization.startswith("Bearer ") else ""
        if not _token_matches(bearer_token, api_token):
            raise HTTPException(
                status_code=401,
                detail="Authentication required.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        response.set_cookie(
            "taparash_session",
            _create_session_cookie(api_token),
            httponly=True,
            secure=True,
            samesite="strict",
            path="/",
            max_age=_SESSION_MAX_AGE_SECONDS,
        )
        response.status_code = 204
        return response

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
        from fastapi import Response as _Response
        from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest
        from taparash.metrics_exporter import TaparashCollector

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
        async def prometheus_metrics_unavailable():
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

    @app.get("/ready", response_model=ReadinessResponse, tags=["meta"])
    async def readiness():
        """Readiness probe for the pipeline and configured DLQ storage."""
        checks = {"pipeline": "ok", "dlq": "disabled"}
        status_code = 200
        if _filter is None:
            checks["pipeline"] = "unavailable"
            status_code = 503
        elif getattr(_filter, "dlq", None) is not None:
            try:
                configured_path = _filter.config.dlq_path or getattr(_filter.dlq, "db_path", None)
                if not configured_path:
                    raise OSError("DLQ database path is not configured")
                db_path = Path(configured_path)
                parent = db_path.parent if str(db_path.parent) else Path(".")
                if not parent.exists() or not parent.is_dir():
                    raise OSError("DLQ database directory is unavailable")
                if not _filter.dlq.verify_storage():
                    raise OSError("DLQ database is not writable")
                checks["dlq"] = "ok"
            except Exception:
                checks["dlq"] = "unavailable"
                status_code = 503
        if status_code != 200:
            raise HTTPException(
                status_code=status_code,
                detail={"status": "not_ready", "version": __version__, "checks": checks},
            )
        return ReadinessResponse(status="ready", version=__version__, checks=checks)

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
        _validate_text_batch(
            req.texts, max_items=100, max_item_characters=65_536, max_total_characters=262_144
        )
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
        _validate_text_batch(
            req.texts, max_items=100, max_item_characters=65_536, max_total_characters=262_144
        )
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
        authorization = websocket.headers.get("authorization", "")
        bearer_token = authorization[7:] if authorization.startswith("Bearer ") else ""
        session_token = websocket.cookies.get("taparash_session", "")
        bearer_authenticated = _token_matches(bearer_token, api_token)
        session_authenticated = _valid_session_cookie(session_token, api_token)
        if session_authenticated and not _valid_origin_list(
            websocket.headers.get("origin", ""), websocket.url
        ):
            await websocket.close(code=1008)
            return
        if not (bearer_authenticated or session_authenticated):
            await websocket.close(code=1008)
            return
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
        messages_received = 0
        connection_deadline = asyncio.get_running_loop().time() + 300
        await websocket.send_json(
            {
                "type": "started",
                "run_id": run_id,
                "profile": profile or "server-config",
            }
        )

        try:
            while True:
                remaining_seconds = connection_deadline - asyncio.get_running_loop().time()
                if remaining_seconds <= 0 or messages_received >= 1000 or total >= 100:
                    await websocket.close(code=1008)
                    return
                try:
                    raw_message = await asyncio.wait_for(
                        websocket.receive_text(), timeout=remaining_seconds
                    )
                except asyncio.TimeoutError:
                    await websocket.close(code=1008)
                    return
                messages_received += 1
                if len(raw_message.encode("utf-8")) > 65_536:
                    await websocket.close(code=1009)
                    return
                try:
                    message = json.loads(raw_message)
                except json.JSONDecodeError:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "detail": "Each stream message must contain valid JSON.",
                        }
                    )
                    continue
                if not isinstance(message, dict):
                    await websocket.send_json(
                        {
                            "type": "error",
                            "detail": "Each stream message must be a JSON object.",
                        }
                    )
                    continue
                if message.get("type") == "finish":
                    await websocket.send_json(
                        {
                            "type": "summary",
                            "run_id": run_id,
                            "total": total,
                            "accepted_count": accepted,
                            "rejected_count": rejected,
                        }
                    )
                    break
                if message.get("type") != "chunk" or not isinstance(message.get("text"), str):
                    await websocket.send_json(
                        {
                            "type": "error",
                            "detail": "Send {type: 'chunk', text: '...'} or {type: 'finish'}.",
                        }
                    )
                    continue

                text = message["text"]
                if len(text) > 65_536:
                    await websocket.close(code=1009)
                    return
                remaining_seconds = connection_deadline - asyncio.get_running_loop().time()
                if remaining_seconds <= 0:
                    await websocket.close(code=1008)
                    return
                try:
                    result = await asyncio.wait_for(
                        stream_filter.aprocess_single(text), timeout=remaining_seconds
                    )
                except asyncio.TimeoutError:
                    await websocket.close(code=1008)
                    return
                total += 1
                if result.is_valid:
                    accepted += 1
                else:
                    rejected += 1
                await websocket.send_json(
                    {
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
                    }
                )
        except WebSocketDisconnect:
            return

    @app.post("/filter/single", response_model=SingleFilterResponse, tags=["filter"])
    async def filter_single(req: SingleFilterRequest):
        """Filter a single text chunk through all quality gates."""
        if len(req.text) > 65_536:
            raise HTTPException(status_code=413, detail="Text exceeds the maximum allowed length.")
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
        _validate_text_batch(
            req.texts, max_items=100, max_item_characters=16_384, max_total_characters=262_144
        )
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
        if len(req.text) > 16_384:
            raise HTTPException(status_code=413, detail="Text exceeds the maximum allowed length.")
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
    from .config import QualityConfig
    from .config_io import load_config

    config_path = os.environ.get("TAPARASH_CONFIG")
    if config_path:
        try:
            config = load_config(config_path)
        except Exception:
            config = QualityConfig(enable_dlq=False)
    else:
        config = QualityConfig(enable_dlq=False)
    return create_app(config)


def __getattr__(name: str):
    """Build the conventional ASGI app lazily so importing helpers needs no secret."""
    if name == "app":
        app_instance = _build_default_app()
        globals()["app"] = app_instance
        return app_instance
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
