"""Transactional job repository, outbox persistence, backoff, and serialization."""

import json
import random
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.config import settings
from app.core.database import (
    JobEventModel,
    JobModel,
    OutboxEventModel,
    SandboxConfigModel,
    SandboxWebhookEventModel,
    SessionLocal,
    WebhookCircuitBreakerModel,
    WebhookDeliveryModel,
    init_db,
    utc_now,
)
from app.core.security import seal_password_token
from app.errors import ErrorCode, ProcessingError
from app.pipeline.lane_router import LANE_HEAVY_OCR
from app.schemas.jobs import (
    CircuitBreakerView,
    JobEventView,
    JobStatus,
    JobView,
    SandboxWebhookEventView,
    WebhookDeliveryView,
)


def stream_for_lane(lane: str) -> str:
    """Map logical lane name to its Redis Stream key."""
    return settings.STREAM_HEAVY_OCR if lane == LANE_HEAVY_OCR else settings.STREAM_FAST_DIGITAL


def normalize_endpoint_key(webhook_url: str) -> str:
    """Normalize webhook URL to scheme://host[:port]/path for circuit breaker isolation."""
    parsed = urlparse(webhook_url.strip())
    path = parsed.path.rstrip("/") or "/"
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}{path}"


def compute_backoff_seconds(attempt_number: int, jitter_ratio: float = 0.20) -> float:
    """Compute exponential backoff (2s -> 8s -> 32s) plus bounded positive jitter."""
    exponent = max(0, attempt_number - 1)
    base = float(2 * (4 ** exponent))
    jitter = random.uniform(0.0, base * jitter_ratio)
    return round(base + jitter, 3)


def event_model_to_view(ev: JobEventModel) -> JobEventView:
    try:
        meta = json.loads(ev.metadata_json) if ev.metadata_json else {}
    except Exception:
        meta = {}
    return JobEventView(
        id=ev.id,
        job_id=ev.job_id,
        status=ev.status,
        lane=ev.lane,
        worker_id=ev.worker_id,
        attempt=ev.attempt,
        message=ev.message,
        metadata=meta,
        created_at=ev.created_at,
    )


def delivery_model_to_view(d: WebhookDeliveryModel) -> WebhookDeliveryView:
    return WebhookDeliveryView(
        id=d.id,
        job_id=d.job_id,
        endpoint_key=d.endpoint_key,
        webhook_url=d.webhook_url,
        attempt_number=d.attempt_number,
        status=d.status,
        http_status=d.http_status,
        latency_ms=d.latency_ms,
        signature_header=d.signature_header,
        response_excerpt=d.response_excerpt,
        error_message=d.error_message,
        next_retry_at=d.next_retry_at,
        created_at=d.created_at,
    )


def circuit_breaker_to_view(cb: WebhookCircuitBreakerModel) -> CircuitBreakerView:
    return CircuitBreakerView(
        endpoint_key=cb.endpoint_key,
        state=cb.state,
        consecutive_failures=cb.consecutive_failures,
        total_failures=cb.total_failures,
        total_successes=cb.total_successes,
        last_failure_at=cb.last_failure_at,
        opened_at=cb.opened_at,
        cooldown_until=cb.cooldown_until,
        last_error=cb.last_error,
        updated_at=cb.updated_at,
    )


def job_model_to_view(job: JobModel, include_children: bool = True) -> JobView:
    error_problem: Optional[Dict[str, Any]] = None
    if job.error_problem_json:
        try:
            error_problem = json.loads(job.error_problem_json)
        except Exception:
            error_problem = None

    events = [event_model_to_view(e) for e in job.events] if include_children else []
    deliveries = [delivery_model_to_view(d) for d in job.deliveries] if include_children else []

    return JobView(
        id=job.id,
        idempotency_key=job.idempotency_key,
        filename=job.filename,
        sha256=job.sha256,
        file_size_bytes=job.file_size_bytes,
        object_key=job.object_key,
        lane=job.lane,
        status=job.status,
        stage_detail=job.stage_detail,
        webhook_url=job.webhook_url,
        statement_id=job.statement_id,
        attempt_count=job.attempt_count,
        max_attempts=job.max_attempts,
        next_retry_at=job.next_retry_at,
        lease_owner=job.lease_owner,
        lease_expires_at=job.lease_expires_at,
        heartbeat_at=job.heartbeat_at,
        error_code=job.error_code,
        error_problem=error_problem,
        failure_kind=job.failure_kind,
        webhook_status=job.webhook_status,
        webhook_attempt_count=job.webhook_attempt_count,
        webhook_next_retry_at=job.webhook_next_retry_at,
        ingest_latency_ms=job.ingest_latency_ms,
        processing_latency_ms=job.processing_latency_ms,
        created_at=job.created_at,
        updated_at=job.updated_at,
        completed_at=job.completed_at,
        events=events,
        deliveries=deliveries,
    )


def sandbox_event_to_view(ev: SandboxWebhookEventModel) -> SandboxWebhookEventView:
    try:
        headers = json.loads(ev.headers_json) if ev.headers_json else {}
    except Exception:
        headers = {}
    parsed = None
    if ev.parsed_json:
        try:
            parsed = json.loads(ev.parsed_json)
        except Exception:
            parsed = None
    return SandboxWebhookEventView(
        id=ev.id,
        job_id=ev.job_id,
        headers=headers,
        raw_body=ev.raw_body,
        parsed_json=parsed,
        signature_header=ev.signature_header,
        hmac_status=ev.hmac_status,
        hmac_reason=ev.hmac_reason,
        simulated_http_status=ev.simulated_http_status,
        received_at=ev.received_at,
    )


class JobRepository:
    """ACID repository managing jobs, transactional outbox events, DLQ replay, and ledger views."""

    def __init__(self):
        init_db()

    def create_job_with_outbox(
        self,
        *,
        job_id: str,
        filename: str,
        sha256: str,
        file_size_bytes: int,
        object_key: str,
        lane: str,
        idempotency_key: Optional[str] = None,
        webhook_url: Optional[str] = None,
        password: Optional[str] = None,
        ingest_latency_ms: Optional[float] = None,
    ) -> Tuple[JobView, bool, JobEventView]:
        """Insert Job + initial JobEvent + OutboxEvent inside a single DB transaction.

        Returns (job_view, idempotent_replay, initial_event_view).
        """
        now = utc_now()
        clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        clean_webhook = webhook_url.strip() if webhook_url and webhook_url.strip() else None
        sealed_pw = seal_password_token(password, job_id) if password else None

        with SessionLocal() as session:
            if clean_idem:
                existing = session.scalars(
                    select(JobModel)
                    .options(selectinload(JobModel.events), selectinload(JobModel.deliveries))
                    .where(JobModel.idempotency_key == clean_idem)
                ).first()
                if existing:
                    if existing.sha256 != sha256:
                        raise ProcessingError(
                            code=ErrorCode.IDEMPOTENCY_CONFLICT,
                            message="Idempotency-Key was already used for a different PDF payload (SHA-256 mismatch).",
                            details={
                                "idempotency_key": clean_idem,
                                "existing_sha256": existing.sha256,
                                "incoming_sha256": sha256,
                            },
                            status_code=409,
                        )
                    view = job_model_to_view(existing)
                    last_ev = view.events[-1] if view.events else JobEventView(
                        id=0,
                        job_id=existing.id,
                        status=existing.status,
                        lane=existing.lane,
                        attempt=existing.attempt_count,
                        message="Idempotent replay",
                        created_at=now,
                    )
                    return view, True, last_ev

            job = JobModel(
                id=job_id,
                idempotency_key=clean_idem,
                filename=filename,
                sha256=sha256,
                file_size_bytes=file_size_bytes,
                object_key=object_key,
                lane=lane,
                status=JobStatus.QUEUED.value,
                stage_detail=f"Queued on {lane} lane",
                webhook_url=clean_webhook,
                encrypted_password_token=sealed_pw,
                attempt_count=0,
                max_attempts=settings.JOB_MAX_ATTEMPTS,
                ingest_latency_ms=ingest_latency_ms,
                created_at=now,
                updated_at=now,
            )
            ev = JobEventModel(
                job_id=job_id,
                status=JobStatus.QUEUED.value,
                lane=lane,
                attempt=0,
                message=f"Accepted by gateway; SHA-256 {sha256[:12]}... streamed to object store ({lane})",
                metadata_json=json.dumps(
                    {
                        "sha256": sha256,
                        "file_size_bytes": file_size_bytes,
                        "object_key": object_key,
                    }
                ),
                created_at=now,
            )
            outbox = OutboxEventModel(
                aggregate_type="job",
                aggregate_id=job_id,
                event_type="JOB_ENQUEUE",
                stream_name=stream_for_lane(lane),
                payload_json=json.dumps({"job_id": job_id, "lane": lane}),
                created_at=now,
            )

            session.add(job)
            session.add(ev)
            session.add(outbox)
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                if clean_idem:
                    existing = session.scalars(
                        select(JobModel)
                        .options(selectinload(JobModel.events), selectinload(JobModel.deliveries))
                        .where(JobModel.idempotency_key == clean_idem)
                    ).first()
                    if existing and existing.sha256 == sha256:
                        view = job_model_to_view(existing)
                        return view, True, view.events[-1]
                raise ProcessingError(
                    code=ErrorCode.IDEMPOTENCY_CONFLICT,
                    message="Idempotency-Key conflict.",
                    status_code=409,
                )

            session.refresh(job)
            session.refresh(ev)
            view = job_model_to_view(job)
            return view, False, event_model_to_view(ev)

    def get_job(self, job_id: str) -> Optional[JobView]:
        with SessionLocal() as session:
            job = session.scalars(
                select(JobModel)
                .options(selectinload(JobModel.events), selectinload(JobModel.deliveries))
                .where(JobModel.id == job_id)
            ).first()
            return job_model_to_view(job) if job else None

    def list_jobs(
        self,
        status: Optional[str] = None,
        lane: Optional[str] = None,
        limit: int = 50,
    ) -> List[JobView]:
        with SessionLocal() as session:
            stmt = (
                select(JobModel)
                .options(selectinload(JobModel.events), selectinload(JobModel.deliveries))
                .order_by(JobModel.created_at.desc())
                .limit(limit)
            )
            if status:
                stmt = stmt.where(JobModel.status == status)
            if lane:
                stmt = stmt.where(JobModel.lane == lane)
            jobs = session.scalars(stmt).all()
            return [job_model_to_view(j) for j in jobs]

    def get_events_after(self, job_id: str, after_id: int = 0) -> List[JobEventView]:
        with SessionLocal() as session:
            rows = session.scalars(
                select(JobEventModel)
                .where(JobEventModel.job_id == job_id, JobEventModel.id > after_id)
                .order_by(JobEventModel.id.asc())
            ).all()
            return [event_model_to_view(r) for r in rows]

    def replay_job(
        self,
        job_id: str,
        password: Optional[str] = None,
        webhook_url: Optional[str] = None,
    ) -> Tuple[JobView, JobEventView]:
        """Requeue a DLQ or failed job via transactional outbox with optional credential override."""
        now = utc_now()
        with SessionLocal() as session:
            job = session.scalars(
                select(JobModel)
                .options(selectinload(JobModel.events), selectinload(JobModel.deliveries))
                .where(JobModel.id == job_id)
            ).first()
            if not job:
                raise ProcessingError(
                    code=ErrorCode.PARSE_FAILED,
                    message=f"Job {job_id} not found.",
                    status_code=404,
                )

            if password is not None:
                job.encrypted_password_token = seal_password_token(password, job_id) if password else None
            if webhook_url is not None:
                job.webhook_url = webhook_url.strip() or None

            # If job already reconciled and only webhook failed, replay webhook dispatch only
            if job.statement_id and job.status == JobStatus.WEBHOOK_FAILED.value and job.webhook_url:
                job.webhook_status = "PENDING"
                job.webhook_attempt_count = 0
                job.webhook_next_retry_at = None
                job.updated_at = now
                ev = JobEventModel(
                    job_id=job.id,
                    status="REPLAYED",
                    lane=job.lane,
                    attempt=job.attempt_count,
                    message="Manual replay requested for webhook dispatch",
                    created_at=now,
                )
                outbox = OutboxEventModel(
                    aggregate_type="webhook",
                    aggregate_id=job.id,
                    event_type="WEBHOOK_DISPATCH",
                    stream_name=settings.STREAM_WEBHOOKS,
                    payload_json=json.dumps({"job_id": job.id, "statement_id": job.statement_id}),
                    created_at=now,
                )
            else:
                job.status = JobStatus.QUEUED.value
                job.stage_detail = f"Replayed from {job.error_code or 'DLQ'} onto {job.lane}"
                job.attempt_count = 0
                job.next_retry_at = None
                job.lease_owner = None
                job.lease_expires_at = None
                job.error_code = None
                job.error_problem_json = None
                job.failure_kind = None
                job.completed_at = None
                job.updated_at = now

                ev = JobEventModel(
                    job_id=job.id,
                    status=JobStatus.QUEUED.value,
                    lane=job.lane,
                    attempt=0,
                    message="1-click Replay triggered from DLQ; re-queued via transactional outbox",
                    metadata_json=json.dumps({"replayed": True, "password_updated": password is not None}),
                    created_at=now,
                )
                outbox = OutboxEventModel(
                    aggregate_type="job",
                    aggregate_id=job.id,
                    event_type="JOB_ENQUEUE",
                    stream_name=stream_for_lane(job.lane),
                    payload_json=json.dumps({"job_id": job.id, "lane": job.lane}),
                    created_at=now,
                )

            session.add(ev)
            session.add(outbox)
            session.commit()
            session.refresh(job)
            session.refresh(ev)
            return job_model_to_view(job), event_model_to_view(ev)

    def retry_webhook(self, job_id: str) -> Tuple[JobView, JobEventView]:
        """Enqueue a manual webhook redelivery for an already-reconciled job."""
        now = utc_now()
        with SessionLocal() as session:
            job = session.scalars(
                select(JobModel)
                .options(selectinload(JobModel.events), selectinload(JobModel.deliveries))
                .where(JobModel.id == job_id)
            ).first()
            if not job or not job.statement_id or not job.webhook_url:
                raise ProcessingError(
                    code=ErrorCode.PARSE_FAILED,
                    message="Job must be reconciled and have a webhook_url configured to retry delivery.",
                    status_code=400,
                )
            job.webhook_status = "PENDING"
            job.webhook_next_retry_at = None
            job.updated_at = now
            ev = JobEventModel(
                job_id=job.id,
                status="WEBHOOK_RETRY_QUEUED",
                lane=job.lane,
                attempt=job.webhook_attempt_count,
                message="Manual webhook redelivery queued",
                created_at=now,
            )
            outbox = OutboxEventModel(
                aggregate_type="webhook",
                aggregate_id=job.id,
                event_type="WEBHOOK_DISPATCH",
                stream_name=settings.STREAM_WEBHOOKS,
                payload_json=json.dumps({"job_id": job.id, "statement_id": job.statement_id}),
                created_at=now,
            )
            session.add(ev)
            session.add(outbox)
            session.commit()
            session.refresh(job)
            session.refresh(ev)
            return job_model_to_view(job), event_model_to_view(ev)

    def list_circuit_breakers(self) -> List[CircuitBreakerView]:
        with SessionLocal() as session:
            rows = session.scalars(
                select(WebhookCircuitBreakerModel).order_by(WebhookCircuitBreakerModel.updated_at.desc())
            ).all()
            return [circuit_breaker_to_view(r) for r in rows]

    def reset_circuit_breaker(self, endpoint_key: Optional[str] = None) -> int:
        now = utc_now()
        with SessionLocal() as session:
            stmt = select(WebhookCircuitBreakerModel)
            if endpoint_key:
                stmt = stmt.where(WebhookCircuitBreakerModel.endpoint_key == endpoint_key)
            rows = session.scalars(stmt).all()
            for r in rows:
                r.state = "CLOSED"
                r.consecutive_failures = 0
                r.cooldown_until = None
                r.opened_at = None
                r.last_error = None
                r.updated_at = now
            session.commit()
            return len(rows)

    def get_or_init_sandbox_config(self) -> SandboxConfigModel:
        with SessionLocal() as session:
            cfg = session.get(SandboxConfigModel, 1)
            if not cfg:
                cfg = SandboxConfigModel(
                    id=1,
                    mode="healthy_200",
                    signing_secret=settings.WEBHOOK_SIGNING_SECRET,
                    delay_ms=0,
                    updated_at=utc_now(),
                )
                session.add(cfg)
                session.commit()
                session.refresh(cfg)
            session.expunge(cfg)
            return cfg

    def update_sandbox_config(
        self,
        mode: str,
        signing_secret: Optional[str] = None,
        delay_ms: Optional[int] = None,
    ) -> SandboxConfigModel:
        now = utc_now()
        with SessionLocal() as session:
            cfg = session.get(SandboxConfigModel, 1)
            if not cfg:
                cfg = SandboxConfigModel(
                    id=1,
                    mode=mode,
                    signing_secret=signing_secret or settings.WEBHOOK_SIGNING_SECRET,
                    delay_ms=delay_ms if delay_ms is not None else 0,
                    updated_at=now,
                )
                session.add(cfg)
            else:
                cfg.mode = mode
                if signing_secret is not None and signing_secret.strip():
                    cfg.signing_secret = signing_secret.strip()
                if delay_ms is not None:
                    cfg.delay_ms = max(0, min(delay_ms, 15000))
                cfg.updated_at = now
            session.commit()
            session.refresh(cfg)
            session.expunge(cfg)
            return cfg

    def list_sandbox_events(self, limit: int = 50) -> List[SandboxWebhookEventView]:
        with SessionLocal() as session:
            rows = session.scalars(
                select(SandboxWebhookEventModel)
                .order_by(SandboxWebhookEventModel.received_at.desc())
                .limit(limit)
            ).all()
            return [sandbox_event_to_view(r) for r in rows]

    def clear_sandbox_events(self) -> int:
        with SessionLocal() as session:
            count = session.query(SandboxWebhookEventModel).delete()
            session.commit()
            return int(count)


job_repo = JobRepository()
