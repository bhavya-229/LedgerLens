"""Pydantic schemas for async ingestion jobs, DLQ, SSE events, webhooks, and sandbox."""

from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class JobStatus(str, Enum):
    QUEUED = "QUEUED"
    STORED = "STORED"
    EXTRACTING = "EXTRACTING"
    RECONCILED = "RECONCILED"
    WEBHOOK_DELIVERED = "WEBHOOK_DELIVERED"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    DLQ = "DLQ"
    WEBHOOK_FAILED = "WEBHOOK_FAILED"


class JobEventView(BaseModel):
    id: int
    job_id: str
    status: str
    lane: Optional[str] = None
    worker_id: Optional[str] = None
    attempt: int = 0
    message: str
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class WebhookDeliveryView(BaseModel):
    id: str
    job_id: str
    endpoint_key: str
    webhook_url: str
    attempt_number: int
    status: str
    http_status: Optional[int] = None
    latency_ms: Optional[float] = None
    signature_header: Optional[str] = None
    response_excerpt: Optional[str] = None
    error_message: Optional[str] = None
    next_retry_at: Optional[datetime] = None
    created_at: datetime


class CircuitBreakerView(BaseModel):
    endpoint_key: str
    state: str
    consecutive_failures: int
    total_failures: int
    total_successes: int
    last_failure_at: Optional[datetime] = None
    opened_at: Optional[datetime] = None
    cooldown_until: Optional[datetime] = None
    last_error: Optional[str] = None
    updated_at: datetime


class JobView(BaseModel):
    id: str
    idempotency_key: Optional[str] = None
    filename: str
    sha256: str
    file_size_bytes: int
    object_key: str
    lane: str
    status: str
    stage_detail: Optional[str] = None
    webhook_url: Optional[str] = None
    statement_id: Optional[str] = None
    attempt_count: int
    max_attempts: int
    next_retry_at: Optional[datetime] = None
    lease_owner: Optional[str] = None
    lease_expires_at: Optional[datetime] = None
    heartbeat_at: Optional[datetime] = None
    error_code: Optional[str] = None
    error_problem: Optional[Dict[str, Any]] = None
    failure_kind: Optional[str] = None
    webhook_status: Optional[str] = None
    webhook_attempt_count: int = 0
    webhook_next_retry_at: Optional[datetime] = None
    ingest_latency_ms: Optional[float] = None
    processing_latency_ms: Optional[float] = None
    created_at: datetime
    updated_at: datetime
    completed_at: Optional[datetime] = None
    events: List[JobEventView] = Field(default_factory=list)
    deliveries: List[WebhookDeliveryView] = Field(default_factory=list)


class JobAcceptedResponse(BaseModel):
    job_id: str
    status: str
    lane: str
    sha256: str
    file_size_bytes: int
    idempotency_key: Optional[str] = None
    idempotent_replay: bool = False
    ingest_latency_ms: float
    links: Dict[str, str]


class ReplayJobRequest(BaseModel):
    password: Optional[str] = None
    webhook_url: Optional[str] = None


class SandboxModeRequest(BaseModel):
    mode: str  # healthy_200 | fail_500 | timeout | tamper_verify
    signing_secret: Optional[str] = None
    delay_ms: Optional[int] = None


class SandboxWebhookEventView(BaseModel):
    id: str
    job_id: Optional[str] = None
    headers: Dict[str, Any] = Field(default_factory=dict)
    raw_body: str
    parsed_json: Optional[Dict[str, Any]] = None
    signature_header: Optional[str] = None
    hmac_status: str
    hmac_reason: str
    simulated_http_status: int
    received_at: datetime


class SandboxStateResponse(BaseModel):
    mode: str
    signing_secret: str
    delay_ms: int
    internal_webhook_url: str
    events: List[SandboxWebhookEventView] = Field(default_factory=list)
