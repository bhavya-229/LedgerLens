"""Async Stripe-style signed webhook dispatcher with delivery ledger and per-endpoint circuit breaker."""

from datetime import timedelta
import json
import os
import signal
import socket
import time
from typing import Any, Optional
import uuid

import httpx

from app.config import settings
from app.core.database import (
    JobEventModel,
    JobModel,
    SessionLocal,
    WebhookCircuitBreakerModel,
    WebhookDeliveryModel,
    init_db,
    utc_now,
)
from app.core.jobs_repo import (
    compute_backoff_seconds,
    event_model_to_view,
    job_model_to_view,
    normalize_endpoint_key,
)
from app.core.queue import emit_job_sse, queue_broker
from app.core.security import sign_webhook_payload
from app.core.storage import statement_store
from app.schemas.jobs import JobStatus

_RUNNING = True


def _handle_stop(_signum, _frame):
    global _RUNNING
    _RUNNING = False


def _get_or_create_breaker(session, endpoint_key: str) -> WebhookCircuitBreakerModel:
    cb = session.get(WebhookCircuitBreakerModel, endpoint_key)
    if not cb:
        cb = WebhookCircuitBreakerModel(
            endpoint_key=endpoint_key,
            state="CLOSED",
            consecutive_failures=0,
            total_failures=0,
            total_successes=0,
            updated_at=utc_now(),
        )
        session.add(cb)
        session.flush()
    return cb


def dispatch_webhook_for_job(
    job_id: str,
    *,
    broker: Any = None,
    http_client: Optional[httpx.Client] = None,
) -> Optional[str]:
    """Deliver signed webhook for a reconciled job, updating ledger & endpoint circuit breaker."""
    active_broker = broker or queue_broker
    now = utc_now()

    with SessionLocal() as session:
        job = session.get(JobModel, job_id)
        if not job or not job.webhook_url or not job.statement_id:
            return None

        webhook_url = job.webhook_url
        endpoint_key = normalize_endpoint_key(webhook_url)
        cb = _get_or_create_breaker(session, endpoint_key)

        # Short-circuit if endpoint circuit breaker is OPEN and cooldown has not expired
        if cb.state == "OPEN" and cb.cooldown_until and now < cb.cooldown_until:
            defer_until = cb.cooldown_until + timedelta(seconds=1)
            delivery_id = str(uuid.uuid4())
            attempt_num = job.webhook_attempt_count + 1
            payload_dict = {
                "event_id": f"evt_{delivery_id[:12]}",
                "event_type": "statement.reconciled",
                "job_id": job.id,
                "statement_id": job.statement_id,
            }
            ledger = WebhookDeliveryModel(
                id=delivery_id,
                job_id=job.id,
                endpoint_key=endpoint_key,
                webhook_url=webhook_url,
                attempt_number=attempt_num,
                status="CIRCUIT_OPEN",
                http_status=None,
                latency_ms=0.0,
                signature_header=None,
                request_payload_json=json.dumps(payload_dict),
                error_message=f"Circuit OPEN for {endpoint_key}; deferred until {defer_until.isoformat()}",
                next_retry_at=defer_until,
                created_at=now,
            )
            job.webhook_status = "RETRYING"
            job.webhook_next_retry_at = defer_until
            job.stage_detail = f"Webhook deferred (circuit OPEN for {endpoint_key})"
            job.updated_at = now
            ev = JobEventModel(
                job_id=job.id,
                status="WEBHOOK_CIRCUIT_OPEN",
                lane=job.lane,
                worker_id="webhook-dispatcher",
                attempt=attempt_num,
                message=f"Circuit breaker OPEN for {endpoint_key}; deferred without blocking other endpoints",
                metadata_json=json.dumps({"endpoint_key": endpoint_key, "cooldown_until": defer_until.isoformat()}),
                created_at=now,
            )
            session.add(ledger)
            session.add(ev)
            session.commit()
            session.refresh(job)
            session.refresh(ev)
            sse_payload = {
                "type": "job_update",
                "job": job_model_to_view(job).model_dump(mode="json"),
                "event": event_model_to_view(ev).model_dump(mode="json"),
            }
            emit_job_sse(active_broker, job.id, sse_payload)
            return "CIRCUIT_OPEN"

        if cb.state == "OPEN" and (not cb.cooldown_until or now >= cb.cooldown_until):
            cb.state = "HALF_OPEN"
            cb.updated_at = now

        statement = statement_store.get(job.statement_id)
        delivery_id = str(uuid.uuid4())
        event_id = f"evt_{uuid.uuid4().hex[:16]}"
        payload_dict = {
            "event_id": event_id,
            "event_type": "statement.reconciled",
            "created_at": now.isoformat(),
            "job_id": job.id,
            "statement_id": job.statement_id,
            "sha256": job.sha256,
            "lane": job.lane,
            "transaction_count": len(statement.transactions) if statement else 0,
            "reconciliation_summary": (
                statement.reconciliation_summary.model_dump(mode="json") if statement else {}
            ),
            "links": {
                "statement": f"/api/v1/statements/{job.statement_id}",
                "job": f"/v1/jobs/{job.id}",
            },
        }
        raw_body = json.dumps(payload_dict, separators=(",", ":"), sort_keys=True)
        signing_secret = job.webhook_secret or settings.WEBHOOK_SIGNING_SECRET
        sig_header, _ = sign_webhook_payload(raw_body, secret=signing_secret)
        attempt_num = job.webhook_attempt_count + 1
        session.commit()

    # Execute HTTP delivery outside DB transaction lock
    headers = {
        "Content-Type": "application/json",
        "X-Signature": sig_header,
        "X-LedgerLens-Event-Id": event_id,
        "X-LedgerLens-Delivery-Id": delivery_id,
        "User-Agent": "LedgerLens-WebhookDispatcher/1.0",
    }

    http_status: Optional[int] = None
    response_excerpt: Optional[str] = None
    error_message: Optional[str] = None
    succeeded = False

    t0 = time.perf_counter()
    try:
        if http_client is not None:
            resp = http_client.post(webhook_url, content=raw_body.encode("utf-8"), headers=headers)
        else:
            with httpx.Client(timeout=settings.WEBHOOK_TIMEOUT_SECONDS) as client:
                resp = client.post(webhook_url, content=raw_body.encode("utf-8"), headers=headers)
        http_status = resp.status_code
        response_excerpt = (resp.text or "")[:500]
        if 200 <= resp.status_code < 300:
            succeeded = True
        else:
            error_message = f"HTTP {resp.status_code} from webhook receiver"
    except Exception as exc:
        error_message = f"{type(exc).__name__}: {exc}"
    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    finish_now = utc_now()
    with SessionLocal() as session:
        job = session.get(JobModel, job_id)
        if not job:
            return None
        cb = _get_or_create_breaker(session, endpoint_key)
        job.webhook_attempt_count = attempt_num
        job.updated_at = finish_now

        if succeeded:
            cb.state = "CLOSED"
            cb.consecutive_failures = 0
            cb.total_successes += 1
            cb.opened_at = None
            cb.cooldown_until = None
            cb.last_error = None
            cb.updated_at = finish_now

            ledger = WebhookDeliveryModel(
                id=delivery_id,
                job_id=job.id,
                endpoint_key=endpoint_key,
                webhook_url=webhook_url,
                attempt_number=attempt_num,
                status="SUCCEEDED",
                http_status=http_status,
                latency_ms=latency_ms,
                signature_header=sig_header,
                request_payload_json=raw_body,
                response_excerpt=response_excerpt,
                created_at=finish_now,
            )
            job.webhook_status = "SUCCEEDED"
            job.webhook_next_retry_at = None
            job.status = JobStatus.WEBHOOK_DELIVERED.value
            job.completed_at = finish_now
            job.stage_detail = f"Signed webhook delivered (HTTP {http_status} in {latency_ms}ms)"
            ev = JobEventModel(
                job_id=job.id,
                status=JobStatus.WEBHOOK_DELIVERED.value,
                lane=job.lane,
                worker_id="webhook-dispatcher",
                attempt=attempt_num,
                message=f"Signed webhook delivered to {webhook_url} (HTTP {http_status}, {latency_ms}ms)",
                metadata_json=json.dumps({"http_status": http_status, "latency_ms": latency_ms, "delivery_id": delivery_id}),
                created_at=finish_now,
            )
            final_state = JobStatus.WEBHOOK_DELIVERED.value
        else:
            cb.consecutive_failures += 1
            cb.total_failures += 1
            cb.last_failure_at = finish_now
            cb.last_error = error_message
            cb.updated_at = finish_now

            if cb.state == "HALF_OPEN" or cb.consecutive_failures >= settings.WEBHOOK_CB_FAILURE_THRESHOLD:
                cb.state = "OPEN"
                cb.opened_at = finish_now
                cb.cooldown_until = finish_now + timedelta(seconds=settings.WEBHOOK_CB_COOLDOWN_SECONDS)

            exhausted = attempt_num >= settings.WEBHOOK_MAX_ATTEMPTS
            next_retry_at: Optional[Any] = None
            if not exhausted:
                delay_s = compute_backoff_seconds(attempt_num)
                candidate_retry = finish_now + timedelta(seconds=delay_s)
                if cb.state == "OPEN" and cb.cooldown_until and cb.cooldown_until > candidate_retry:
                    candidate_retry = cb.cooldown_until + timedelta(seconds=1)
                next_retry_at = candidate_retry
                delivery_status = "RETRYING"
                job.webhook_status = "RETRYING"
                job.webhook_next_retry_at = next_retry_at
                job.stage_detail = f"Webhook retry scheduled (attempt {attempt_num}/{settings.WEBHOOK_MAX_ATTEMPTS})"
                ev_status = "WEBHOOK_RETRY_SCHEDULED"
                ev_msg = (
                    f"Webhook attempt {attempt_num} failed ({error_message}); retry at {next_retry_at.isoformat()}"
                )
                final_state = "RETRYING"
            else:
                delivery_status = "FAILED"
                job.webhook_status = "FAILED"
                job.webhook_next_retry_at = None
                job.status = JobStatus.WEBHOOK_FAILED.value
                job.completed_at = finish_now
                job.stage_detail = f"Webhook delivery failed after {attempt_num} attempts"
                ev_status = JobStatus.WEBHOOK_FAILED.value
                ev_msg = f"Webhook exhausted {attempt_num} attempts ({error_message})"
                final_state = JobStatus.WEBHOOK_FAILED.value

            ledger = WebhookDeliveryModel(
                id=delivery_id,
                job_id=job.id,
                endpoint_key=endpoint_key,
                webhook_url=webhook_url,
                attempt_number=attempt_num,
                status=delivery_status,
                http_status=http_status,
                latency_ms=latency_ms,
                signature_header=sig_header,
                request_payload_json=raw_body,
                response_excerpt=response_excerpt,
                error_message=error_message,
                next_retry_at=next_retry_at,
                created_at=finish_now,
            )
            ev = JobEventModel(
                job_id=job.id,
                status=ev_status,
                lane=job.lane,
                worker_id="webhook-dispatcher",
                attempt=attempt_num,
                message=ev_msg,
                metadata_json=json.dumps(
                    {
                        "http_status": http_status,
                        "latency_ms": latency_ms,
                        "circuit_state": cb.state,
                        "error": error_message,
                    }
                ),
                created_at=finish_now,
            )

        session.add(ledger)
        session.add(ev)
        session.commit()
        session.refresh(job)
        session.refresh(ev)
        sse_payload = {
            "type": "job_update",
            "job": job_model_to_view(job).model_dump(mode="json"),
            "event": event_model_to_view(ev).model_dump(mode="json"),
        }

    emit_job_sse(active_broker, job_id, sse_payload)
    return final_state


def poll_webhooks_once(
    consumer_name: str = "webhook-dispatcher-1",
    broker: Any = None,
    http_client: Optional[httpx.Client] = None,
    block_ms: int = 1000,
) -> int:
    """Consume webhook dispatch jobs from Redis Stream and deliver signed payloads."""
    active_broker = broker or queue_broker
    messages = active_broker.read_group(
        settings.STREAM_WEBHOOKS,
        settings.CONSUMER_GROUP_WEBHOOKS,
        consumer_name,
        count=5,
        block_ms=block_ms,
    )
    processed = 0
    for msg in messages:
        job_id = msg.fields.get("job_id")
        if job_id:
            dispatch_webhook_for_job(job_id, broker=active_broker, http_client=http_client)
            processed += 1
        active_broker.ack(settings.STREAM_WEBHOOKS, settings.CONSUMER_GROUP_WEBHOOKS, msg.message_id)
    return processed


def main() -> None:
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGTERM, _handle_stop)
    init_db()
    queue_broker.ensure_all_groups()
    consumer = os.environ.get("WORKER_ID") or f"webhook-{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
    print(f"[webhook-dispatcher] Started {consumer}")

    while _RUNNING:
        try:
            poll_webhooks_once(consumer_name=consumer, block_ms=1000)
        except Exception as exc:
            print(f"[webhook-dispatcher] Error: {exc}")
            time.sleep(1.0)


if __name__ == "__main__":
    main()
