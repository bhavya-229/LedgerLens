"""Async ingestion gateway, job monitor queries, DLQ replay, circuit breakers, and SSE endpoints."""

import asyncio
import io
import json
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse
import uuid

from fastapi import APIRouter, File, Form, Header, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import StreamingResponse
import pikepdf

from app.api.v1.statements import SAMPLE_MAP, get_samples_dir
from app.config import settings
from app.core.jobs_repo import job_repo
from app.core.object_store import object_store
from app.core.queue import emit_job_sse, queue_broker
from app.errors import ErrorCode, ProcessingError
from app.pipeline.lane_router import LANE_FAST_DIGITAL, LANE_HEAVY_OCR, route_intake_lane
from app.schemas.jobs import (
    CircuitBreakerView,
    JobAcceptedResponse,
    JobView,
    ReplayJobRequest,
)

router = APIRouter(prefix="/v1", tags=["Async Jobs & Queues"])


def _validate_webhook_url(url: Optional[str]) -> Optional[str]:
    if not url or not url.strip():
        return None
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ProcessingError(
            code=ErrorCode.PARSE_FAILED,
            message="webhook_url must be a valid http:// or https:// URL.",
            status_code=400,
        )
    return cleaned


def _enqueue_stream_to_job(
    *,
    file_stream,
    filename: str,
    idempotency_key: Optional[str],
    webhook_url: Optional[str],
    password: Optional[str],
    lane_override: Optional[str],
    response: Response,
) -> JobAcceptedResponse:
    t0 = time.perf_counter()
    clean_webhook = _validate_webhook_url(webhook_url)
    job_id = str(uuid.uuid4())
    object_key = f"jobs/{job_id}.pdf"

    stored = object_store.upload_stream(file_stream, object_key, max_mb=settings.MAX_UPLOAD_MB)
    lane = (
        lane_override
        if lane_override in (LANE_FAST_DIGITAL, LANE_HEAVY_OCR)
        else route_intake_lane(stored.sample_bytes, stored.size_bytes, filename)
    )

    pre_commit_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    job_view, is_replay, ev_view = job_repo.create_job_with_outbox(
        job_id=job_id,
        filename=filename,
        sha256=stored.sha256,
        file_size_bytes=stored.size_bytes,
        object_key=object_key,
        lane=lane,
        idempotency_key=idempotency_key,
        webhook_url=clean_webhook,
        password=password,
        ingest_latency_ms=pre_commit_ms,
    )

    if is_replay:
        # Remove newly uploaded duplicate object when returning idempotent job
        if job_view.object_key != object_key:
            object_store.delete_object(object_key)
    else:
        emit_job_sse(
            queue_broker,
            job_view.id,
            {
                "type": "job_update",
                "job": job_view.model_dump(mode="json"),
                "event": ev_view.model_dump(mode="json"),
            },
        )

    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    response.headers["X-Ingest-Latency-Ms"] = str(total_ms)
    if is_replay:
        response.headers["X-Idempotent-Replay"] = "true"

    return JobAcceptedResponse(
        job_id=job_view.id,
        status=job_view.status,
        lane=job_view.lane,
        sha256=job_view.sha256,
        file_size_bytes=job_view.file_size_bytes,
        idempotency_key=job_view.idempotency_key,
        idempotent_replay=is_replay,
        ingest_latency_ms=total_ms,
        links={
            "self": f"/v1/jobs/{job_view.id}",
            "events": f"/v1/jobs/{job_view.id}/events",
            "replay": f"/v1/jobs/{job_view.id}/replay",
        },
    )


@router.post("/jobs", response_model=JobAcceptedResponse, status_code=status.HTTP_202_ACCEPTED)
def create_async_job(
    response: Response,
    file: UploadFile = File(...),
    webhook_url: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
    lane_override: Optional[str] = Form(None),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    """Fast async ingestion gateway returning 202 Accepted after MinIO upload + Outbox transaction."""
    try:
        return _enqueue_stream_to_job(
            file_stream=file.file,
            filename=file.filename or "statement.pdf",
            idempotency_key=idempotency_key,
            webhook_url=webhook_url,
            password=password,
            lane_override=lane_override,
            response=response,
        )
    except ProcessingError as pe:
        raise HTTPException(status_code=pe.status_code, detail=pe.to_problem_dict())


@router.post(
    "/jobs/samples/{sample_key}",
    response_model=JobAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def create_sample_async_job(
    sample_key: str,
    response: Response,
    webhook_url: Optional[str] = Form(None),
    password: Optional[str] = Form(None),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
):
    """Enqueue a bundled sample PDF or synthetic DLQ failure fixture into the async pipeline."""
    if sample_key == "corrupt_header":
        buf = io.BytesIO(b"CORRUPT_HEADER_NOT_A_PDF_0000")
        return _enqueue_stream_to_job(
            file_stream=buf,
            filename="corrupt_header_demo.pdf",
            idempotency_key=idempotency_key,
            webhook_url=webhook_url,
            password=None,
            lane_override=LANE_FAST_DIGITAL,
            response=response,
        )

    if sample_key == "bad_key":
        sample_filename, _ = SAMPLE_MAP["encrypted"]
        file_path = get_samples_dir() / sample_filename
        if not file_path.exists():
            raise HTTPException(status_code=404, detail="Encrypted sample PDF not found.")
        with open(file_path, "rb") as f:
            return _enqueue_stream_to_job(
                file_stream=f,
                filename="encrypted_bad_key_demo.pdf",
                idempotency_key=idempotency_key,
                webhook_url=webhook_url,
                password=password or "wrong-demo-key",
                lane_override=LANE_FAST_DIGITAL,
                response=response,
            )

    if sample_key not in SAMPLE_MAP:
        raise HTTPException(status_code=400, detail="Unknown sample key.")

    sample_filename, display_name = SAMPLE_MAP[sample_key]
    file_path = get_samples_dir() / sample_filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Sample PDF not found.")

    lane_hint = LANE_HEAVY_OCR if sample_key == "au100" else None
    with open(file_path, "rb") as f:
        return _enqueue_stream_to_job(
            file_stream=f,
            filename=display_name,
            idempotency_key=idempotency_key,
            webhook_url=webhook_url,
            password=password,
            lane_override=lane_hint,
            response=response,
        )


@router.get("/jobs", response_model=List[JobView])
def list_jobs(
    status_filter: Optional[str] = Query(None, alias="status"),
    lane: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
):
    """List async jobs with optional status and lane filtering."""
    return job_repo.list_jobs(status=status_filter, lane=lane, limit=limit)


@router.get("/jobs/metrics")
def get_queue_metrics():
    """Return live Redis Stream depths, DLQ count, and active job breakdown."""
    all_jobs = job_repo.list_jobs(limit=200)
    counts: Dict[str, int] = {}
    for j in all_jobs:
        counts[j.status] = counts.get(j.status, 0) + 1
    return {
        "streams": {
            "fast_digital": queue_broker.stream_depth(settings.STREAM_FAST_DIGITAL),
            "heavy_ocr": queue_broker.stream_depth(settings.STREAM_HEAVY_OCR),
            "webhooks": queue_broker.stream_depth(settings.STREAM_WEBHOOKS),
        },
        "status_counts": counts,
        "total_jobs": len(all_jobs),
    }


def _format_sse(event: str, data: Dict[str, Any], event_id: Optional[int] = None) -> str:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append(f"data: {json.dumps(data)}")
    return "\n".join(lines) + "\n\n"


@router.get("/jobs/events")
async def stream_all_job_events(request: Request):
    """Global Server-Sent Events stream for real-time pipeline monitor updates."""

    async def event_generator():
        snapshot = [j.model_dump(mode="json") for j in job_repo.list_jobs(limit=50)]
        yield _format_sse("snapshot", {"jobs": snapshot})

        async for msg in queue_broker.subscribe_sse(["job_events:all"]):
            if await request.is_disconnected():
                break
            if msg["type"] == "ping":
                yield ": keepalive\n\n"
                continue
            payload = msg["data"]
            ev_id = payload.get("event", {}).get("id")
            yield _format_sse("job_update", payload, event_id=ev_id)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/jobs/{job_id}/events")
async def stream_job_events(
    job_id: str,
    request: Request,
    after_id: int = Query(0, ge=0),
    close_on_terminal: bool = Query(False),
    last_event_id: Optional[str] = Header(None, alias="Last-Event-ID"),
):
    """Per-job SSE stream with DB catch-up snapshot and Redis Pub/Sub live updates."""
    job = job_repo.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")

    resume_after = after_id
    if last_event_id and last_event_id.isdigit():
        resume_after = max(resume_after, int(last_event_id))

    terminal_statuses = {"WEBHOOK_DELIVERED", "DLQ", "WEBHOOK_FAILED"}

    async def event_generator():
        yield _format_sse("snapshot", {"job": job.model_dump(mode="json")})

        for ev in job_repo.get_events_after(job_id, after_id=resume_after):
            yield _format_sse(
                "job_update",
                {"job": job.model_dump(mode="json"), "event": ev.model_dump(mode="json")},
                event_id=ev.id,
            )

        is_terminal = job.status in terminal_statuses or (
            job.status == "RECONCILED" and not job.webhook_url
        )
        if close_on_terminal and is_terminal:
            return

        async for msg in queue_broker.subscribe_sse([f"job_events:{job_id}"]):
            if await request.is_disconnected():
                break
            if msg["type"] == "ping":
                yield ": keepalive\n\n"
                continue
            payload = msg["data"]
            ev_id = payload.get("event", {}).get("id")
            yield _format_sse("job_update", payload, event_id=ev_id)
            if close_on_terminal:
                latest_status = payload.get("job", {}).get("status")
                has_webhook = bool(payload.get("job", {}).get("webhook_url"))
                if latest_status in terminal_statuses or (
                    latest_status == "RECONCILED" and not has_webhook
                ):
                    break

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/jobs/{job_id}", response_model=JobView)
def get_job_details(job_id: str):
    """Get job state, timeline events, RFC 7807 diagnostics, and webhook delivery ledger."""
    job = job_repo.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found.")
    return job


@router.post("/jobs/{job_id}/replay", response_model=JobView, status_code=status.HTTP_202_ACCEPTED)
def replay_dlq_job(job_id: str, payload: Optional[ReplayJobRequest] = None):
    """1-click Replay API for DLQ or failed jobs (supports password/webhook override)."""
    try:
        req = payload or ReplayJobRequest()
        job_view, ev_view = job_repo.replay_job(
            job_id,
            password=req.password,
            webhook_url=req.webhook_url,
        )
        emit_job_sse(
            queue_broker,
            job_view.id,
            {
                "type": "job_update",
                "job": job_view.model_dump(mode="json"),
                "event": ev_view.model_dump(mode="json"),
            },
        )
        return job_view
    except ProcessingError as pe:
        raise HTTPException(status_code=pe.status_code, detail=pe.to_problem_dict())


@router.post("/jobs/{job_id}/webhook/retry", response_model=JobView, status_code=status.HTTP_202_ACCEPTED)
def retry_job_webhook(job_id: str):
    """Trigger immediate webhook redelivery for a reconciled job."""
    try:
        job_view, ev_view = job_repo.retry_webhook(job_id)
        emit_job_sse(
            queue_broker,
            job_view.id,
            {
                "type": "job_update",
                "job": job_view.model_dump(mode="json"),
                "event": ev_view.model_dump(mode="json"),
            },
        )
        return job_view
    except ProcessingError as pe:
        raise HTTPException(status_code=pe.status_code, detail=pe.to_problem_dict())


@router.get("/webhooks/circuit-breakers", response_model=List[CircuitBreakerView])
def list_circuit_breakers():
    """Inspect per-endpoint webhook circuit breaker states."""
    return job_repo.list_circuit_breakers()


@router.post("/webhooks/circuit-breakers/reset")
def reset_circuit_breakers(endpoint_key: Optional[str] = Query(None)):
    """Reset circuit breaker state(s) back to CLOSED."""
    reset_count = job_repo.reset_circuit_breaker(endpoint_key=endpoint_key)
    return {"status": "reset", "count": reset_count}
