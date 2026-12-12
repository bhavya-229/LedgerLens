"""Visibility-lease reaper and delayed retry scheduler for crashed workers & backoff queues."""

from datetime import timedelta
import json
import signal
import time
from typing import Any, Dict, List, Tuple

from sqlalchemy import select

from app.config import settings
from app.core.database import (
    JobEventModel,
    JobModel,
    OutboxEventModel,
    SessionLocal,
    WebhookCircuitBreakerModel,
    init_db,
    utc_now,
)
from app.core.jobs_repo import (
    event_model_to_view,
    job_model_to_view,
    normalize_endpoint_key,
    stream_for_lane,
)
from app.core.queue import emit_job_sse, queue_broker
from app.errors import ErrorCode, ProcessingError
from app.schemas.jobs import JobStatus

_RUNNING = True


def _handle_stop(_signum, _frame):
    global _RUNNING
    _RUNNING = False


def reap_once(broker: Any = None) -> Dict[str, int]:
    """Reclaim expired worker leases, schedule due job retries, and enqueue due webhook retries."""
    active_broker = broker or queue_broker
    now = utc_now()
    sse_notifications: List[Tuple[str, dict]] = []
    stats = {"reaped_leases": 0, "due_job_retries": 0, "due_webhook_retries": 0, "autoclaimed_pel": 0}

    with SessionLocal() as session:
        # 1. Reclaim expired worker leases (crashed mid-OCR or mid-extract)
        stale_jobs = session.scalars(
            select(JobModel).where(
                JobModel.status == JobStatus.EXTRACTING.value,
                JobModel.lease_expires_at.is_not(None),
                JobModel.lease_expires_at < now,
            )
        ).all()

        for job in stale_jobs:
            stale_owner = job.lease_owner or "unknown"
            job.lease_owner = None
            job.lease_expires_at = None
            job.updated_at = now
            stats["reaped_leases"] += 1

            if job.attempt_count < job.max_attempts:
                job.status = JobStatus.QUEUED.value
                job.stage_detail = f"Lease expired on {stale_owner}; re-queued by reaper"
                ev = JobEventModel(
                    job_id=job.id,
                    status="REAPED",
                    lane=job.lane,
                    worker_id="reaper",
                    attempt=job.attempt_count,
                    message=f"Worker lease expired ({stale_owner}); reclaimed and re-queued via outbox",
                    metadata_json=json.dumps({"stale_worker": stale_owner}),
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
            else:
                pe = ProcessingError(
                    code=ErrorCode.WORKER_LEASE_EXHAUSTED,
                    message=f"Worker lease expired repeatedly (last owner: {stale_owner}).",
                    status_code=500,
                )
                job.status = JobStatus.DLQ.value
                job.failure_kind = "LEASE_EXHAUSTED"
                job.error_code = ErrorCode.WORKER_LEASE_EXHAUSTED.value
                job.error_problem_json = json.dumps(pe.to_problem_dict(request_id=job.id))
                job.completed_at = now
                job.stage_detail = "Moved to DLQ after repeated worker crashes"
                ev = JobEventModel(
                    job_id=job.id,
                    status=JobStatus.DLQ.value,
                    lane=job.lane,
                    worker_id="reaper",
                    attempt=job.attempt_count,
                    message=f"Lease expired on {stale_owner} and max attempts exhausted; moved to DLQ",
                    created_at=now,
                )
                session.add(ev)

            session.flush()
            sse_notifications.append(
                (
                    job.id,
                    {
                        "type": "job_update",
                        "job": job_model_to_view(job).model_dump(mode="json"),
                        "event": event_model_to_view(ev).model_dump(mode="json"),
                    },
                )
            )

        # 2. Enqueue due transient job retries
        due_jobs = session.scalars(
            select(JobModel).where(
                JobModel.status == JobStatus.RETRY_SCHEDULED.value,
                JobModel.next_retry_at.is_not(None),
                JobModel.next_retry_at <= now,
            )
        ).all()

        for job in due_jobs:
            job.status = JobStatus.QUEUED.value
            job.next_retry_at = None
            job.stage_detail = f"Retry backoff elapsed; re-queued to {job.lane}"
            job.updated_at = now
            stats["due_job_retries"] += 1

            ev = JobEventModel(
                job_id=job.id,
                status=JobStatus.QUEUED.value,
                lane=job.lane,
                worker_id="reaper",
                attempt=job.attempt_count,
                message=f"Backoff window elapsed; re-enqueued to {job.lane} via outbox",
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
            session.flush()
            sse_notifications.append(
                (
                    job.id,
                    {
                        "type": "job_update",
                        "job": job_model_to_view(job).model_dump(mode="json"),
                        "event": event_model_to_view(ev).model_dump(mode="json"),
                    },
                )
            )

        # 3. Enqueue due webhook retries (respecting open circuit cooldown)
        due_webhooks = session.scalars(
            select(JobModel).where(
                JobModel.webhook_status == "RETRYING",
                JobModel.webhook_next_retry_at.is_not(None),
                JobModel.webhook_next_retry_at <= now,
            )
        ).all()

        for job in due_webhooks:
            if not job.webhook_url or not job.statement_id:
                continue
            endpoint_key = normalize_endpoint_key(job.webhook_url)
            cb = session.get(WebhookCircuitBreakerModel, endpoint_key)
            if cb and cb.state == "OPEN" and cb.cooldown_until and cb.cooldown_until > now:
                # Defer until cooldown expires without polluting stream
                job.webhook_next_retry_at = cb.cooldown_until + timedelta(seconds=1)
                job.updated_at = now
                continue

            job.webhook_status = "PENDING"
            job.webhook_next_retry_at = None
            job.updated_at = now
            stats["due_webhook_retries"] += 1

            outbox = OutboxEventModel(
                aggregate_type="webhook",
                aggregate_id=job.id,
                event_type="WEBHOOK_DISPATCH",
                stream_name=settings.STREAM_WEBHOOKS,
                payload_json=json.dumps({"job_id": job.id, "statement_id": job.statement_id}),
                created_at=now,
            )
            session.add(outbox)

        session.commit()

    # 4. Clean orphaned PEL entries in Redis Streams whose DB state is no longer held by dead consumer
    idle_ms = settings.WORKER_LEASE_SECONDS * 1000
    for stream_name, group_name in (
        (settings.STREAM_FAST_DIGITAL, settings.CONSUMER_GROUP_FAST),
        (settings.STREAM_HEAVY_OCR, settings.CONSUMER_GROUP_OCR),
    ):
        try:
            claimed = active_broker.autoclaim(stream_name, group_name, "reaper", min_idle_ms=idle_ms, count=20)
            for msg in claimed:
                active_broker.ack(stream_name, group_name, msg.message_id)
                stats["autoclaimed_pel"] += 1
        except Exception:
            pass

    for job_id, payload in sse_notifications:
        emit_job_sse(active_broker, job_id, payload)

    return stats


def main() -> None:
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)
    init_db()
    queue_broker.ensure_all_groups()
    print("[reaper] Started lease reaper & retry scheduler.")

    while _RUNNING:
        try:
            reap_once()
        except Exception as exc:
            print(f"[reaper] Error: {exc}")
        time.sleep(settings.REAPER_POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
