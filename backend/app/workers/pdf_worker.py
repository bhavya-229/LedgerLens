"""Dual-lane distributed PDF processing worker with lease heartbeat, smart retry, and DLQ."""

from datetime import timedelta
import json
import os
from pathlib import Path
import signal
import socket
import tempfile
import threading
import time
from typing import Any, Optional
import uuid

from app.config import settings
from app.core.database import (
    JobEventModel,
    JobModel,
    OutboxEventModel,
    SessionLocal,
    init_db,
    utc_now,
)
from app.core.jobs_repo import (
    compute_backoff_seconds,
    event_model_to_view,
    job_model_to_view,
    stream_for_lane,
)
from app.core.object_store import object_store
from app.core.queue import emit_job_sse, queue_broker
from app.core.security import unseal_password_token
from app.core.storage import statement_store
from app.errors import ErrorCode, ProcessingError
from app.pipeline.intake import compute_sha256_and_validate_magic, inspect_pdf_structure
from app.pipeline.lane_router import LANE_FAST_DIGITAL, LANE_HEAVY_OCR
from app.pipeline.runner import RerouteToHeavyOcr, run_pipeline_on_file
from app.schemas.jobs import JobStatus

PERMANENT_ERROR_CODES = {
    ErrorCode.NOT_A_PDF,
    ErrorCode.PDF_CORRUPT,
    ErrorCode.PDF_ENCRYPTED_BAD_KEY,
    ErrorCode.PDF_ENCRYPTED,
    ErrorCode.WRONG_PASSWORD,
    ErrorCode.FILE_EMPTY,
    ErrorCode.FILE_TOO_LARGE,
    ErrorCode.TOO_MANY_PAGES,
    ErrorCode.UNSUPPORTED_DOCUMENT,
    ErrorCode.NO_TRANSACTIONS_FOUND,
}

_RUNNING = True


def _handle_stop(_signum, _frame):
    global _RUNNING
    _RUNNING = False


def _claim_job_lease(job_id: str, worker_id: str, lane: str) -> Optional[dict]:
    """Atomically acquire a processing lease on a queued/stored job."""
    now = utc_now()
    expires_at = now + timedelta(seconds=settings.WORKER_LEASE_SECONDS)
    claimable_statuses = {
        JobStatus.QUEUED.value,
        JobStatus.STORED.value,
        JobStatus.RETRY_SCHEDULED.value,
    }

    with SessionLocal() as session:
        job = session.get(JobModel, job_id)
        if not job:
            return None
        if job.status not in claimable_statuses:
            # Allow reclaiming if existing lease already expired
            if not (job.status == JobStatus.EXTRACTING.value and job.lease_expires_at and job.lease_expires_at < now):
                return None

        job.status = JobStatus.EXTRACTING.value
        job.attempt_count += 1
        job.lease_owner = worker_id
        job.lease_expires_at = expires_at
        job.heartbeat_at = now
        job.next_retry_at = None
        job.stage_detail = f"Leased by {worker_id} on {lane}"
        job.updated_at = now

        ev = JobEventModel(
            job_id=job.id,
            status=JobStatus.EXTRACTING.value,
            lane=lane,
            worker_id=worker_id,
            attempt=job.attempt_count,
            message=f"Worker {worker_id} acquired {settings.WORKER_LEASE_SECONDS}s visibility lease (attempt {job.attempt_count}/{job.max_attempts})",
            metadata_json=json.dumps({"lease_expires_at": expires_at.isoformat()}),
            created_at=now,
        )
        session.add(ev)
        session.commit()
        session.refresh(job)
        session.refresh(ev)

        snapshot = {
            "id": job.id,
            "filename": job.filename,
            "sha256": job.sha256,
            "file_size_bytes": job.file_size_bytes,
            "object_key": job.object_key,
            "encrypted_password_token": job.encrypted_password_token,
            "attempt_count": job.attempt_count,
            "max_attempts": job.max_attempts,
            "webhook_url": job.webhook_url,
            "sse_payload": {
                "type": "job_update",
                "job": job_model_to_view(job).model_dump(mode="json"),
                "event": event_model_to_view(ev).model_dump(mode="json"),
            },
        }
    return snapshot


def _renew_lease(job_id: str, worker_id: str) -> None:
    now = utc_now()
    expires_at = now + timedelta(seconds=settings.WORKER_LEASE_SECONDS)
    with SessionLocal() as session:
        job = session.get(JobModel, job_id)
        if job and job.lease_owner == worker_id and job.status == JobStatus.EXTRACTING.value:
            job.lease_expires_at = expires_at
            job.heartbeat_at = now
            job.updated_at = now
            session.commit()


def _start_heartbeat(job_id: str, worker_id: str) -> tuple[threading.Event, threading.Thread]:
    stop_event = threading.Event()

    def _loop():
        interval = max(1.0, float(settings.WORKER_HEARTBEAT_INTERVAL_SECONDS))
        while not stop_event.wait(interval):
            try:
                _renew_lease(job_id, worker_id)
            except Exception:
                pass

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()
    return stop_event, thread


def _reroute_to_heavy_ocr(job_id: str, worker_id: str, broker: Any) -> None:
    now = utc_now()
    with SessionLocal() as session:
        job = session.get(JobModel, job_id)
        if not job:
            return
        job.lane = LANE_HEAVY_OCR
        job.status = JobStatus.QUEUED.value
        job.attempt_count = max(0, job.attempt_count - 1)
        job.lease_owner = None
        job.lease_expires_at = None
        job.stage_detail = "Scanned pages detected; promoted to heavy_ocr"
        job.updated_at = now

        ev = JobEventModel(
            job_id=job.id,
            status="REROUTED",
            lane=LANE_HEAVY_OCR,
            worker_id=worker_id,
            attempt=job.attempt_count,
            message="Scanned/hybrid pages detected on fast_digital; promoted to heavy_ocr queue",
            created_at=now,
        )
        outbox = OutboxEventModel(
            aggregate_type="job",
            aggregate_id=job.id,
            event_type="JOB_ENQUEUE",
            stream_name=stream_for_lane(LANE_HEAVY_OCR),
            payload_json=json.dumps({"job_id": job.id, "lane": LANE_HEAVY_OCR}),
            created_at=now,
        )
        session.add(ev)
        session.add(outbox)
        session.commit()
        session.refresh(job)
        session.refresh(ev)
        payload = {
            "type": "job_update",
            "job": job_model_to_view(job).model_dump(mode="json"),
            "event": event_model_to_view(ev).model_dump(mode="json"),
        }

    emit_job_sse(broker, job_id, payload)


def _handle_failure(
    *,
    job_id: str,
    worker_id: str,
    lane: str,
    error_code: ErrorCode,
    problem_dict: dict,
    broker: Any,
) -> None:
    now = utc_now()
    is_permanent = error_code in PERMANENT_ERROR_CODES

    with SessionLocal() as session:
        job = session.get(JobModel, job_id)
        if not job:
            return

        job.lease_owner = None
        job.lease_expires_at = None
        job.error_code = error_code.value
        job.error_problem_json = json.dumps(problem_dict)
        job.updated_at = now

        if is_permanent or job.attempt_count >= job.max_attempts:
            job.status = JobStatus.DLQ.value
            job.failure_kind = "PERMANENT" if is_permanent else "TRANSIENT_EXHAUSTED"
            job.next_retry_at = None
            job.completed_at = now
            job.stage_detail = f"Moved to DLQ ({error_code.value})"
            ev_msg = (
                f"Permanent failure {error_code.value}: skipped retries and moved to DLQ"
                if is_permanent
                else f"Max attempts ({job.max_attempts}) exhausted on {error_code.value}; moved to DLQ"
            )
            ev = JobEventModel(
                job_id=job.id,
                status=JobStatus.DLQ.value,
                lane=lane,
                worker_id=worker_id,
                attempt=job.attempt_count,
                message=ev_msg,
                metadata_json=json.dumps({"error_code": error_code.value, "permanent": is_permanent}),
                created_at=now,
            )
        else:
            delay_s = compute_backoff_seconds(job.attempt_count)
            next_retry = now + timedelta(seconds=delay_s)
            job.status = JobStatus.RETRY_SCHEDULED.value
            job.failure_kind = "TRANSIENT"
            job.next_retry_at = next_retry
            job.stage_detail = f"Transient failure; retry scheduled in {delay_s:.1f}s"
            ev = JobEventModel(
                job_id=job.id,
                status=JobStatus.RETRY_SCHEDULED.value,
                lane=lane,
                worker_id=worker_id,
                attempt=job.attempt_count,
                message=f"Transient failure ({error_code.value}); retry in {delay_s:.2f}s (attempt {job.attempt_count}/{job.max_attempts})",
                metadata_json=json.dumps(
                    {"error_code": error_code.value, "backoff_seconds": delay_s, "next_retry_at": next_retry.isoformat()}
                ),
                created_at=now,
            )

        session.add(ev)
        session.commit()
        session.refresh(job)
        session.refresh(ev)
        payload = {
            "type": "job_update",
            "job": job_model_to_view(job).model_dump(mode="json"),
            "event": event_model_to_view(ev).model_dump(mode="json"),
        }

    emit_job_sse(broker, job_id, payload)


def process_job_id(
    job_id: str,
    *,
    lane: str = LANE_FAST_DIGITAL,
    worker_id: str = "worker-local",
    broker: Any = None,
    store: Any = None,
) -> Optional[str]:
    """Process a single job end-to-end; returns final job status or None if skipped."""
    active_broker = broker or queue_broker
    active_store = store or object_store

    claim = _claim_job_lease(job_id, worker_id, lane)
    if not claim:
        return None

    emit_job_sse(active_broker, job_id, claim["sse_payload"])
    t_start = time.perf_counter()
    stop_event, hb_thread = _start_heartbeat(job_id, worker_id)

    try:
        with tempfile.TemporaryDirectory(prefix="ledgerlens_job_") as tmp_dir:
            pdf_path = Path(tmp_dir) / f"{job_id}.pdf"
            active_store.download_to_path(claim["object_key"], pdf_path)

            # Deep PDF magic + structural validation (catches corrupt headers -> DLQ)
            with open(pdf_path, "rb") as f_pdf:
                compute_sha256_and_validate_magic(f_pdf, max_mb=settings.MAX_UPLOAD_MB)
            page_count, _, needs_password, _ = inspect_pdf_structure(
                pdf_path, max_pages=settings.MAX_PAGES
            )

            password: Optional[str] = None
            if claim["encrypted_password_token"]:
                password = unseal_password_token(claim["encrypted_password_token"], job_id)

            record = run_pipeline_on_file(
                pdf_path,
                statement_id=job_id,
                original_filename=claim["filename"],
                sha256=claim["sha256"],
                file_size_bytes=claim["file_size_bytes"],
                page_count=page_count,
                password=password,
                needs_password=needs_password,
                check_ocr_reroute=(lane == LANE_FAST_DIGITAL),
                async_bad_key_code=True,
            )

        proc_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        now = utc_now()
        with SessionLocal() as session:
            job = session.get(JobModel, job_id)
            # Fencing check: abort commit if lease was reclaimed by reaper or another worker
            if not job or job.lease_owner != worker_id or job.status != JobStatus.EXTRACTING.value:
                return None

            statement_store.save_in_session(session, record)

            job.statement_id = record.id
            job.status = JobStatus.RECONCILED.value
            job.lease_owner = None
            job.lease_expires_at = None
            job.error_code = None
            job.error_problem_json = None
            job.failure_kind = None
            job.processing_latency_ms = proc_ms
            job.stage_detail = (
                f"Reconciled {len(record.transactions)} txns • quality {record.reconciliation_summary.quality_score:.1f}%"
            )
            job.updated_at = now

            ev = JobEventModel(
                job_id=job.id,
                status=JobStatus.RECONCILED.value,
                lane=lane,
                worker_id=worker_id,
                attempt=job.attempt_count,
                message=(
                    f"Extracted {len(record.transactions)} transactions & reconciled in {proc_ms}ms "
                    f"(quality {record.reconciliation_summary.quality_score:.1f}%)"
                ),
                metadata_json=json.dumps(
                    {
                        "statement_id": record.id,
                        "transaction_count": len(record.transactions),
                        "quality_score": record.reconciliation_summary.quality_score,
                    }
                ),
                created_at=now,
            )
            session.add(ev)

            if job.webhook_url:
                job.webhook_status = "PENDING"
                outbox = OutboxEventModel(
                    aggregate_type="webhook",
                    aggregate_id=job.id,
                    event_type="WEBHOOK_DISPATCH",
                    stream_name=settings.STREAM_WEBHOOKS,
                    payload_json=json.dumps({"job_id": job.id, "statement_id": record.id}),
                    created_at=now,
                )
                session.add(outbox)
            else:
                job.completed_at = now

            session.commit()
            session.refresh(job)
            session.refresh(ev)
            sse_payload = {
                "type": "job_update",
                "job": job_model_to_view(job).model_dump(mode="json"),
                "event": event_model_to_view(ev).model_dump(mode="json"),
            }

        emit_job_sse(active_broker, job_id, sse_payload)
        return JobStatus.RECONCILED.value

    except RerouteToHeavyOcr:
        _reroute_to_heavy_ocr(job_id, worker_id, active_broker)
        return "REROUTED"

    except ProcessingError as pe:
        problem = pe.to_problem_dict(request_id=job_id)
        _handle_failure(
            job_id=job_id,
            worker_id=worker_id,
            lane=lane,
            error_code=pe.code,
            problem_dict=problem,
            broker=active_broker,
        )
        return JobStatus.DLQ.value if pe.code in PERMANENT_ERROR_CODES else JobStatus.RETRY_SCHEDULED.value

    except Exception as exc:
        pe = ProcessingError(
            code=ErrorCode.PARSE_FAILED,
            message=f"Unexpected worker exception: {exc}",
            status_code=500,
        )
        _handle_failure(
            job_id=job_id,
            worker_id=worker_id,
            lane=lane,
            error_code=ErrorCode.PARSE_FAILED,
            problem_dict=pe.to_problem_dict(request_id=job_id),
            broker=active_broker,
        )
        return JobStatus.RETRY_SCHEDULED.value

    finally:
        stop_event.set()
        hb_thread.join(timeout=1.0)


def poll_lane_once(
    lane: str,
    worker_id: str,
    broker: Any = None,
    store: Any = None,
    block_ms: int = 1000,
) -> int:
    """Read and process available messages from the given lane's Redis Stream."""
    active_broker = broker or queue_broker
    stream_name = stream_for_lane(lane)
    group_name = (
        settings.CONSUMER_GROUP_OCR if lane == LANE_HEAVY_OCR else settings.CONSUMER_GROUP_FAST
    )
    messages = active_broker.read_group(stream_name, group_name, worker_id, count=1, block_ms=block_ms)
    processed = 0
    for msg in messages:
        job_id = msg.fields.get("job_id")
        if job_id:
            process_job_id(job_id, lane=lane, worker_id=worker_id, broker=active_broker, store=store)
            processed += 1
        active_broker.ack(stream_name, group_name, msg.message_id)
    return processed


def main() -> None:
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)
    init_db()
    object_store.ensure_bucket()

    lane = os.environ.get("WORKER_LANE", LANE_FAST_DIGITAL)
    worker_id = os.environ.get("WORKER_ID") or f"{lane}-{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
    queue_broker.ensure_all_groups()
    print(f"[pdf-worker:{lane}] Started worker {worker_id}")

    while _RUNNING:
        try:
            poll_lane_once(lane=lane, worker_id=worker_id, block_ms=1000)
        except Exception as exc:
            print(f"[pdf-worker:{lane}] Error: {exc}")
            time.sleep(1.0)


if __name__ == "__main__":
    main()
