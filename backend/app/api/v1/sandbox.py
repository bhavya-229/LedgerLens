"""Built-in Webhook Receiver Sandbox with Stripe-style HMAC verification and failure simulation."""

import asyncio
import json
from typing import Any, Dict, Optional
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse

from app.config import settings
from app.core.database import SandboxWebhookEventModel, SessionLocal, utc_now
from app.core.jobs_repo import job_repo, sandbox_event_to_view
from app.core.queue import queue_broker
from app.core.security import verify_webhook_signature
from app.schemas.jobs import SandboxModeRequest, SandboxStateResponse

router = APIRouter(prefix="/v1/sandbox", tags=["Webhook Sandbox"])


def _get_internal_webhook_url(_request: Request) -> str:
    return settings.SANDBOX_WEBHOOK_URL


@router.post("/webhook")
async def receive_sandbox_webhook(request: Request):
    """Built-in webhook receiver verifying X-Signature HMAC-SHA256 and simulating endpoint behavior."""
    raw_bytes = await request.body()
    raw_body = raw_bytes.decode("utf-8", errors="replace")
    sig_header = request.headers.get("x-signature") or request.headers.get("X-Signature")

    cfg = job_repo.get_or_init_sandbox_config()

    if cfg.mode == "timeout":
        wait_s = max(cfg.delay_ms / 1000.0, settings.WEBHOOK_TIMEOUT_SECONDS + 1.5)
        await asyncio.sleep(wait_s)
    elif cfg.delay_ms > 0:
        await asyncio.sleep(cfg.delay_ms / 1000.0)

    body_for_verify = f"{raw_body} " if cfg.mode == "tamper_verify" else raw_body
    hmac_status, hmac_reason = verify_webhook_signature(
        raw_body=body_for_verify,
        signature_header=sig_header,
        secret=cfg.signing_secret,
        tolerance_seconds=settings.WEBHOOK_REPLAY_TOLERANCE_SECONDS,
    )
    if cfg.mode == "tamper_verify":
        hmac_status = "TAMPERED"
        hmac_reason = "Simulated payload tamper test: body modified before HMAC verification."

    parsed_json: Optional[Dict[str, Any]] = None
    job_id: Optional[str] = None
    try:
        parsed_json = json.loads(raw_body)
        if isinstance(parsed_json, dict):
            job_id = parsed_json.get("job_id")
    except Exception:
        parsed_json = None

    if cfg.mode == "fail_500":
        http_status = 500
    elif cfg.mode == "timeout":
        http_status = 504
    elif hmac_status != "VALID":
        http_status = 401
    else:
        http_status = 200

    safe_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() in ("content-type", "x-signature", "x-ledgerlens-event-id", "x-ledgerlens-delivery-id", "user-agent")
    }

    ev_model = SandboxWebhookEventModel(
        id=str(uuid.uuid4()),
        job_id=job_id,
        headers_json=json.dumps(safe_headers),
        raw_body=raw_body,
        parsed_json=json.dumps(parsed_json) if parsed_json is not None else None,
        signature_header=sig_header,
        hmac_status=hmac_status,
        hmac_reason=hmac_reason,
        simulated_http_status=http_status,
        received_at=utc_now(),
    )
    with SessionLocal() as session:
        session.add(ev_model)
        session.commit()
        session.refresh(ev_model)
        view = sandbox_event_to_view(ev_model)

    queue_broker.publish_sse(
        "sandbox_events",
        {"type": "sandbox_webhook", "event": view.model_dump(mode="json")},
    )

    if http_status >= 400:
        return JSONResponse(
            status_code=http_status,
            content={
                "received": False,
                "hmac_status": hmac_status,
                "reason": hmac_reason,
                "mode": cfg.mode,
            },
        )

    return {
        "received": True,
        "id": view.id,
        "hmac_status": hmac_status,
        "hmac_reason": hmac_reason,
    }


@router.get("/state", response_model=SandboxStateResponse)
def get_sandbox_state(request: Request):
    """Return sandbox receiver mode, secret, internal webhook URL, and captured events."""
    cfg = job_repo.get_or_init_sandbox_config()
    return SandboxStateResponse(
        mode=cfg.mode,
        signing_secret=cfg.signing_secret,
        delay_ms=cfg.delay_ms,
        internal_webhook_url=_get_internal_webhook_url(request),
        events=job_repo.list_sandbox_events(limit=50),
    )


@router.put("/mode", response_model=SandboxStateResponse)
def update_sandbox_mode(payload: SandboxModeRequest, request: Request):
    """Switch sandbox simulation mode (healthy_200, fail_500, timeout, tamper_verify)."""
    allowed = {"healthy_200", "fail_500", "timeout", "tamper_verify"}
    mode = payload.mode if payload.mode in allowed else "healthy_200"
    cfg = job_repo.update_sandbox_config(
        mode=mode,
        signing_secret=payload.signing_secret,
        delay_ms=payload.delay_ms,
    )
    return SandboxStateResponse(
        mode=cfg.mode,
        signing_secret=cfg.signing_secret,
        delay_ms=cfg.delay_ms,
        internal_webhook_url=_get_internal_webhook_url(request),
        events=job_repo.list_sandbox_events(limit=50),
    )


@router.post("/verify")
def verify_arbitrary_webhook_signature(payload: Dict[str, Any]):
    """Interactive helper allowing the UI to verify or tamper-test a raw JSON body + X-Signature."""
    cfg = job_repo.get_or_init_sandbox_config()
    raw_body = str(payload.get("raw_body", ""))
    sig_header = payload.get("signature_header")
    secret = payload.get("signing_secret") or cfg.signing_secret
    hmac_status, reason = verify_webhook_signature(
        raw_body=raw_body,
        signature_header=sig_header,
        secret=secret,
        tolerance_seconds=settings.WEBHOOK_REPLAY_TOLERANCE_SECONDS,
    )
    return {"hmac_status": hmac_status, "reason": reason}


@router.delete("/events")
def clear_sandbox_events():
    """Clear recorded sandbox webhook events."""
    deleted = job_repo.clear_sandbox_events()
    return {"deleted": deleted}


@router.get("/events")
async def stream_sandbox_events(request: Request):
    """SSE stream for real-time Webhook Sandbox arrivals."""

    async def event_generator():
        events = [e.model_dump(mode="json") for e in job_repo.list_sandbox_events(limit=50)]
        yield f"event: snapshot\ndata: {json.dumps({'events': events})}\n\n"
        async for msg in queue_broker.subscribe_sse(["sandbox_events"]):
            if await request.is_disconnected():
                break
            if msg["type"] == "ping":
                yield ": keepalive\n\n"
                continue
            yield f"event: sandbox_webhook\ndata: {json.dumps(msg['data'])}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
