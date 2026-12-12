"""End-to-end tests for async ingestion gateway, outbox, dual-lane workers, reaper, DLQ, HMAC webhooks & sandbox."""

from datetime import timedelta
import io
from pathlib import Path
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.core.database import (
    JobModel,
    OutboxEventModel,
    SandboxConfigModel,
    SandboxWebhookEventModel,
    SessionLocal,
    StatementModel,
    TransactionModel,
    UserRuleModel,
    WebhookCircuitBreakerModel,
    WebhookDeliveryModel,
    utc_now,
)
from app.core.jobs_repo import compute_backoff_seconds
from app.core.object_store import LocalObjectStore
from app.core.queue import InMemoryQueueBroker
from app.core.security import sign_webhook_payload, verify_webhook_signature
from app.errors import ErrorCode, ProcessingError
from app.main import app
from app.pipeline.lane_router import LANE_FAST_DIGITAL, LANE_HEAVY_OCR
from app.workers.outbox_relay import relay_once
from app.workers.pdf_worker import poll_lane_once, process_job_id
from app.workers.reaper import reap_once
from app.workers.webhook_dispatcher import dispatch_webhook_for_job, poll_webhooks_once


@pytest.fixture
def async_env(tmp_path: Path, monkeypatch):
    """Isolate database tables, local object store, and in-memory Redis Streams broker."""
    import app.api.v1.jobs as jobs_api
    import app.api.v1.sandbox as sandbox_api
    import app.core.jobs_repo as jobs_repo_mod
    import app.workers.outbox_relay as relay_mod
    import app.workers.pdf_worker as worker_mod
    import app.workers.reaper as reaper_mod
    import app.workers.webhook_dispatcher as webhook_mod

    store = LocalObjectStore(root_dir=tmp_path / "objects")
    broker = InMemoryQueueBroker()

    for mod in (jobs_api, jobs_repo_mod, sandbox_api, relay_mod, worker_mod, reaper_mod, webhook_mod):
        if hasattr(mod, "queue_broker"):
            monkeypatch.setattr(mod, "queue_broker", broker)
        if hasattr(mod, "object_store"):
            monkeypatch.setattr(mod, "object_store", store)

    with SessionLocal() as session:
        session.query(WebhookDeliveryModel).delete()
        session.query(WebhookCircuitBreakerModel).delete()
        session.query(SandboxWebhookEventModel).delete()
        session.query(SandboxConfigModel).delete()
        session.query(OutboxEventModel).delete()
        session.query(JobModel).delete()
        session.query(TransactionModel).delete()
        session.query(StatementModel).delete()
        session.query(UserRuleModel).delete()
        session.commit()

    client = TestClient(app)
    return {"client": client, "store": store, "broker": broker}


def test_gateway_202_and_idempotency(async_env, sample_digital_pdf: Path):
    """Verify POST /v1/jobs returns 202 Accepted, writes Outbox atomically, and enforces Idempotency-Key."""
    client: TestClient = async_env["client"]
    broker: InMemoryQueueBroker = async_env["broker"]

    with open(sample_digital_pdf, "rb") as f:
        resp1 = client.post(
            "/v1/jobs",
            headers={"Idempotency-Key": "idem-key-1"},
            files={"file": ("cba.pdf", f, "application/pdf")},
            data={"webhook_url": "http://api:8000/v1/sandbox/webhook"},
        )
    assert resp1.status_code == 202
    body1 = resp1.json()
    assert body1["status"] == "QUEUED"
    assert body1["lane"] == LANE_FAST_DIGITAL
    assert body1["idempotent_replay"] is False
    assert "X-Ingest-Latency-Ms" in resp1.headers

    # Outbox exists before relay, stream is still empty -> zero phantom jobs
    assert broker.stream_depth(settings.STREAM_FAST_DIGITAL) == 0

    # Same key + same payload returns idempotent replay
    with open(sample_digital_pdf, "rb") as f:
        resp2 = client.post(
            "/v1/jobs",
            headers={"Idempotency-Key": "idem-key-1"},
            files={"file": ("cba.pdf", f, "application/pdf")},
        )
    assert resp2.status_code == 202
    body2 = resp2.json()
    assert body2["idempotent_replay"] is True
    assert body2["job_id"] == body1["job_id"]

    # Same key + different payload returns 409 conflict
    resp3 = client.post(
        "/v1/jobs",
        headers={"Idempotency-Key": "idem-key-1"},
        files={"file": ("other.pdf", io.BytesIO(b"%PDF-1.4\n%different"), "application/pdf")},
    )
    assert resp3.status_code == 409
    assert resp3.json()["detail"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_dual_lane_processing_and_scanned_reroute(async_env, sample_digital_pdf: Path, sample_scanned_pdf: Path):
    """Verify fast_digital processes native PDFs and auto-reroutes scanned PDFs to heavy_ocr."""
    client: TestClient = async_env["client"]
    broker: InMemoryQueueBroker = async_env["broker"]
    store: LocalObjectStore = async_env["store"]

    # 1. Enqueue digital PDF -> fast_digital -> RECONCILED
    with open(sample_digital_pdf, "rb") as f:
        ack = client.post("/v1/jobs", files={"file": ("digital.pdf", f, "application/pdf")}).json()
    job_id = ack["job_id"]

    assert relay_once(broker=broker) == 1
    assert broker.stream_depth(settings.STREAM_FAST_DIGITAL) == 1
    assert poll_lane_once(LANE_FAST_DIGITAL, "fast-1", broker=broker, store=store, block_ms=10) == 1

    job = client.get(f"/v1/jobs/{job_id}").json()
    assert job["status"] == "RECONCILED"
    assert job["statement_id"] == job_id

    # 2. Force scanned PDF onto fast_digital -> worker-fast reroutes to heavy_ocr without burning attempts
    with open(sample_scanned_pdf, "rb") as f:
        scan_ack = client.post(
            "/v1/jobs",
            files={"file": ("unknown.pdf", f, "application/pdf")},
            data={"lane_override": LANE_FAST_DIGITAL},
        ).json()
    scan_id = scan_ack["job_id"]

    assert relay_once(broker=broker) == 1
    assert poll_lane_once(LANE_FAST_DIGITAL, "fast-1", broker=broker, store=store, block_ms=10) == 1

    mid = client.get(f"/v1/jobs/{scan_id}").json()
    assert mid["lane"] == LANE_HEAVY_OCR
    assert mid["attempt_count"] == 0
    assert any(e["status"] == "REROUTED" for e in mid["events"])

    # Relay publishes rerouted job into heavy_ocr stream
    assert relay_once(broker=broker) == 1
    assert broker.stream_depth(settings.STREAM_HEAVY_OCR) == 1


def test_lease_reaper_recovers_crashed_worker(async_env, sample_digital_pdf: Path):
    """Verify stale worker lease in EXTRACTING gets reclaimed by reaper and completed."""
    client: TestClient = async_env["client"]
    broker: InMemoryQueueBroker = async_env["broker"]
    store: LocalObjectStore = async_env["store"]

    with open(sample_digital_pdf, "rb") as f:
        ack = client.post("/v1/jobs", files={"file": ("crash_test.pdf", f, "application/pdf")}).json()
    job_id = ack["job_id"]

    # Initial outbox relay dispatches to stream and worker begins processing
    assert relay_once(broker=broker) == 1
    initial_msgs = broker.read_group(settings.STREAM_FAST_DIGITAL, settings.CONSUMER_GROUP_FAST, "worker-ocr-dead", count=1, block_ms=10)
    assert len(initial_msgs) == 1

    # Simulate worker crash mid-processing with expired visibility lease
    with SessionLocal() as session:
        job = session.get(JobModel, job_id)
        job.status = "EXTRACTING"
        job.attempt_count = 1
        job.lease_owner = "worker-ocr-dead"
        job.lease_expires_at = utc_now() - timedelta(seconds=10)
        session.commit()

    stats = reap_once(broker=broker)
    assert stats["reaped_leases"] == 1

    assert relay_once(broker=broker) == 1
    assert poll_lane_once(LANE_FAST_DIGITAL, "fast-survivor", broker=broker, store=store, block_ms=10) == 1

    final_job = client.get(f"/v1/jobs/{job_id}").json()
    assert final_job["status"] == "RECONCILED"
    assert any(e["status"] == "REAPED" for e in final_job["events"])


def test_smart_retry_backoff_and_permanent_dlq_replay(
    async_env, sample_encrypted_pdf: Path, monkeypatch
):
    """Verify transient errors schedule 2s->8s->32s backoff while permanent errors go straight to DLQ + Replay."""
    client: TestClient = async_env["client"]
    broker: InMemoryQueueBroker = async_env["broker"]
    store: LocalObjectStore = async_env["store"]

    # Backoff math check (2s -> 8s -> 32s + bounded jitter)
    b1 = compute_backoff_seconds(1, jitter_ratio=0.0)
    b2 = compute_backoff_seconds(2, jitter_ratio=0.0)
    b3 = compute_backoff_seconds(3, jitter_ratio=0.0)
    assert (b1, b2, b3) == (2.0, 8.0, 32.0)

    # 1. Corrupt %PDF- header -> permanent DLQ without retries
    corrupt_ack = client.post("/v1/jobs/samples/corrupt_header").json()
    corrupt_id = corrupt_ack["job_id"]
    relay_once(broker=broker)
    poll_lane_once(LANE_FAST_DIGITAL, "fast-1", broker=broker, store=store, block_ms=10)

    corrupt_job = client.get(f"/v1/jobs/{corrupt_id}").json()
    assert corrupt_job["status"] == "DLQ"
    assert corrupt_job["failure_kind"] == "PERMANENT"
    assert corrupt_job["error_code"] == "NOT_A_PDF"
    assert corrupt_job["attempt_count"] == 1
    assert corrupt_job["error_problem"]["code"] == "NOT_A_PDF"

    # 2. Encrypted PDF with wrong password -> PDF_ENCRYPTED_BAD_KEY DLQ -> 1-click Replay with right password
    with open(sample_encrypted_pdf, "rb") as f:
        enc_ack = client.post(
            "/v1/jobs",
            files={"file": ("locked.pdf", f, "application/pdf")},
            data={"password": "wrong-password"},
        ).json()
    enc_id = enc_ack["job_id"]
    relay_once(broker=broker)
    poll_lane_once(LANE_FAST_DIGITAL, "fast-1", broker=broker, store=store, block_ms=10)

    enc_dlq = client.get(f"/v1/jobs/{enc_id}").json()
    assert enc_dlq["status"] == "DLQ"
    assert enc_dlq["error_code"] == "PDF_ENCRYPTED_BAD_KEY"

    # 1-click replay with correct password ("userpass" from conftest fixture)
    replay_resp = client.post(f"/v1/jobs/{enc_id}/replay", json={"password": "userpass"})
    assert replay_resp.status_code == 202
    assert replay_resp.json()["status"] == "QUEUED"

    relay_once(broker=broker)
    poll_lane_once(LANE_FAST_DIGITAL, "fast-1", broker=broker, store=store, block_ms=10)
    replayed = client.get(f"/v1/jobs/{enc_id}").json()
    assert replayed["status"] == "RECONCILED"
    assert replayed["statement_id"] == enc_id

    # 3. Simulated transient storage failure -> RETRY_SCHEDULED
    def boom_download(*_args, **_kwargs):
        raise ProcessingError(code=ErrorCode.STORAGE_ERROR, message="MinIO hiccup", status_code=503)

    monkeypatch.setattr(store, "download_to_path", boom_download)
    with open(sample_encrypted_pdf, "rb") as f:
        tr_ack = client.post(
            "/v1/jobs",
            files={"file": ("transient.pdf", f, "application/pdf")},
        ).json()
    tr_id = tr_ack["job_id"]
    relay_once(broker=broker)
    process_job_id(tr_id, lane=LANE_FAST_DIGITAL, worker_id="fast-1", broker=broker, store=store)
    tr_job = client.get(f"/v1/jobs/{tr_id}").json()
    assert tr_job["status"] == "RETRY_SCHEDULED"
    assert tr_job["failure_kind"] == "TRANSIENT"
    assert tr_job["next_retry_at"] is not None


def test_stripe_hmac_signing_and_replay_protection():
    """Verify HMAC-SHA256 signature verification and replay timestamp window rejection."""
    body = '{"event_id":"evt_123","status":"RECONCILED"}'
    now_ts = int(time.time())
    sig, _ = sign_webhook_payload(body, secret="whsec_test", timestamp=now_ts)

    status_ok, _ = verify_webhook_signature(body, sig, secret="whsec_test", now_ts=now_ts + 10)
    assert status_ok == "VALID"

    status_tampered, _ = verify_webhook_signature(
        body + " ", sig, secret="whsec_test", now_ts=now_ts + 10
    )
    assert status_tampered == "TAMPERED"

    status_replay, _ = verify_webhook_signature(
        body, sig, secret="whsec_test", tolerance_seconds=300, now_ts=now_ts + 500
    )
    assert status_replay == "REPLAY_EXPIRED"


def test_webhook_dispatcher_sandbox_ledger_and_circuit_breaker(async_env, sample_digital_pdf: Path):
    """Verify signed webhook delivery to sandbox, delivery ledger, and per-endpoint circuit breaker isolation."""
    client: TestClient = async_env["client"]
    broker: InMemoryQueueBroker = async_env["broker"]
    store: LocalObjectStore = async_env["store"]

    # Route outbound webhook calls in-process via httpx.MockTransport to TestClient/FastAPI or mock endpoints
    def transport_handler(request: httpx.Request) -> httpx.Response:
        if "dead-customer.local" in str(request.url):
            return httpx.Response(500, json={"error": "downstream outage"})
        if "healthy-customer.local" in str(request.url):
            return httpx.Response(200, json={"ok": True})
        # Forward to built-in Sandbox endpoint inside FastAPI
        r = client.post(
            "/v1/sandbox/webhook",
            content=request.content,
            headers=dict(request.headers),
        )
        return httpx.Response(r.status_code, content=r.content, headers=dict(r.headers))

    http_client = httpx.Client(transport=httpx.MockTransport(transport_handler))

    # 1. End-to-end delivery to Sandbox (healthy_200)
    with open(sample_digital_pdf, "rb") as f:
        ack = client.post(
            "/v1/jobs",
            files={"file": ("webhook_ok.pdf", f, "application/pdf")},
            data={"webhook_url": "http://api:8000/v1/sandbox/webhook"},
        ).json()
    job_id = ack["job_id"]

    relay_once(broker=broker)
    poll_lane_once(LANE_FAST_DIGITAL, "fast-1", broker=broker, store=store, block_ms=10)
    relay_once(broker=broker)  # relays WEBHOOK_DISPATCH outbox event
    poll_webhooks_once("wh-1", broker=broker, http_client=http_client, block_ms=10)

    job = client.get(f"/v1/jobs/{job_id}").json()
    assert job["status"] == "WEBHOOK_DELIVERED"
    assert len(job["deliveries"]) == 1
    assert job["deliveries"][0]["status"] == "SUCCEEDED"
    assert job["deliveries"][0]["http_status"] == 200

    sb_state = client.get("/v1/sandbox/state").json()
    assert len(sb_state["events"]) == 1
    assert sb_state["events"][0]["hmac_status"] == "VALID"
    assert sb_state["events"][0]["parsed_json"]["job_id"] == job_id

    # 2. Trip circuit breaker on dead-customer.local while healthy-customer.local stays unaffected
    dead_job_ids = []
    for i in range(settings.WEBHOOK_CB_FAILURE_THRESHOLD + 1):
        with open(sample_digital_pdf, "rb") as f:
            d_ack = client.post(
                "/v1/jobs",
                files={"file": (f"dead_{i}.pdf", f, "application/pdf")},
                data={"webhook_url": "http://dead-customer.local/hook"},
            ).json()
        dead_job_ids.append(d_ack["job_id"])

    relay_once(broker=broker)
    for _ in range(len(dead_job_ids)):
        poll_lane_once(LANE_FAST_DIGITAL, "fast-1", broker=broker, store=store, block_ms=10)
    relay_once(broker=broker)

    for jid in dead_job_ids[: settings.WEBHOOK_CB_FAILURE_THRESHOLD]:
        dispatch_webhook_for_job(jid, broker=broker, http_client=http_client)

    breakers = client.get("/v1/webhooks/circuit-breakers").json()
    dead_cb = next(b for b in breakers if "dead-customer.local" in b["endpoint_key"])
    assert dead_cb["state"] == "OPEN"

    # Next job for dead endpoint short-circuits immediately with CIRCUIT_OPEN
    state_short = dispatch_webhook_for_job(dead_job_ids[-1], broker=broker, http_client=http_client)
    assert state_short == "CIRCUIT_OPEN"

    # Meanwhile, healthy-customer.local delivers immediately without being stalled
    with open(sample_digital_pdf, "rb") as f:
        ok_ack = client.post(
            "/v1/jobs",
            files={"file": ("healthy.pdf", f, "application/pdf")},
            data={"webhook_url": "http://healthy-customer.local/hook"},
        ).json()
    relay_once(broker=broker)
    poll_lane_once(LANE_FAST_DIGITAL, "fast-1", broker=broker, store=store, block_ms=10)
    relay_once(broker=broker)
    ok_state = dispatch_webhook_for_job(ok_ack["job_id"], broker=broker, http_client=http_client)
    assert ok_state == "WEBHOOK_DELIVERED"


def test_sse_job_events_stream(async_env, sample_digital_pdf: Path):
    """Verify SSE endpoint streams snapshot and historical events cleanly."""
    client: TestClient = async_env["client"]
    broker: InMemoryQueueBroker = async_env["broker"]
    store: LocalObjectStore = async_env["store"]

    with open(sample_digital_pdf, "rb") as f:
        ack = client.post("/v1/jobs", files={"file": ("sse.pdf", f, "application/pdf")}).json()
    job_id = ack["job_id"]
    relay_once(broker=broker)
    poll_lane_once(LANE_FAST_DIGITAL, "fast-1", broker=broker, store=store, block_ms=10)

    sse_resp = client.get(f"/v1/jobs/{job_id}/events?close_on_terminal=true")
    assert sse_resp.status_code == 200
    assert "text/event-stream" in sse_resp.headers["content-type"]
    assert "event: snapshot" in sse_resp.text
    assert "event: job_update" in sse_resp.text
    assert "RECONCILED" in sse_resp.text
