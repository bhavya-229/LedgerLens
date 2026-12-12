"""Database engine, dialect configuration, and SQLAlchemy 2 ORM models.

Supports PostgreSQL (via DATABASE_URL in Docker Compose / production) as well as
SQLite WAL mode fallback for local zero-dependency development and unit testing.
"""

from datetime import datetime, timezone
import os
from pathlib import Path
import time
from typing import List, Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    create_engine,
    event,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

from app.config import settings


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize a datetime instance to timezone-aware UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class UTCDateTime(TypeDecorator):
    """Dialect-safe UTC DateTime storing TIMESTAMPTZ on Postgres and ISO UTC on SQLite."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value: Optional[datetime], dialect):
        if value is None:
            return None
        return ensure_utc(value)

    def process_result_value(self, value: Optional[datetime], dialect):
        return ensure_utc(value)


def _resolve_database_url() -> str:
    if settings.DATABASE_URL:
        return settings.DATABASE_URL
    env_url = os.environ.get("DATABASE_URL")
    if env_url:
        return env_url

    env_data_dir = os.environ.get("DATA_DIR")
    if env_data_dir:
        db_path = Path(env_data_dir) / "statements.db"
    else:
        base_dir = Path(__file__).resolve().parent.parent.parent.parent
        candidate = base_dir / "data" / "statements.db"
        db_path = candidate if candidate.parent.exists() else Path("data/statements.db").resolve()

    db_path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{db_path.as_posix()}"


DATABASE_URL = _resolve_database_url()
IS_SQLITE = DATABASE_URL.startswith("sqlite")

if IS_SQLITE:
    engine = create_engine(
        DATABASE_URL,
        connect_args={"check_same_thread": False},
        echo=False,
    )

    @event.listens_for(engine, "connect")
    def configure_sqlite_pragmas(dbapi_connection, connection_record):
        """Enable Write-Ahead Logging (WAL) and foreign keys with fallback for Docker volume mounts."""
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
        except Exception:
            cursor.execute("PRAGMA journal_mode=DELETE")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
else:
    engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=20,
        echo=False,
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


class StatementModel(Base):
    """Persisted bank statement header & provenance record."""

    __tablename__ = "statements"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[str] = mapped_column(String(50), nullable=False)

    doc_type_report_json: Mapped[str] = mapped_column(Text, nullable=False)
    reconciliation_summary_json: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    transactions: Mapped[List["TransactionModel"]] = relationship(
        "TransactionModel",
        back_populates="statement",
        cascade="all, delete-orphan",
        order_by="TransactionModel.line_number",
    )


class TransactionModel(Base):
    """Persisted line transaction record."""

    __tablename__ = "transactions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    statement_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("statements.id", ondelete="CASCADE"), index=True, nullable=False
    )
    line_number: Mapped[int] = mapped_column(Integer, nullable=False)
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)

    date: Mapped[str] = mapped_column(String(20), nullable=False)
    date_raw: Mapped[str] = mapped_column(String(50), nullable=False)
    value_date: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    value_date_raw: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    description: Mapped[str] = mapped_column(Text, nullable=False)
    description_raw: Mapped[str] = mapped_column(Text, nullable=False)
    ref_no: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    channel: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    counterparty: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    debit: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    credit: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    amount: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    balance: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    currency: Mapped[str] = mapped_column(String(10), default="AUD")

    raw_debit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    raw_credit: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    raw_balance: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)

    category: Mapped[str] = mapped_column(String(100), nullable=False)
    subcategory: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    category_source: Mapped[str] = mapped_column(String(20), nullable=False)
    category_confidence: Mapped[float] = mapped_column(Float, default=1.0)
    rule_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    ml_top3_json: Mapped[str] = mapped_column(Text, default="[]")

    user_edited: Mapped[bool] = mapped_column(Boolean, default=False)
    flags_json: Mapped[str] = mapped_column(Text, default="[]")
    row_confidence: Mapped[float] = mapped_column(Float, default=100.0)
    bounding_box_json: Mapped[str] = mapped_column(Text, default="[0, 0, 0, 0]")

    statement: Mapped["StatementModel"] = relationship("StatementModel", back_populates="transactions")


class UserRuleModel(Base):
    """Persisted user correction rules for active learning across statements."""

    __tablename__ = "user_rules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pattern: Mapped[str] = mapped_column(String(255), unique=True, index=True, nullable=False)
    category: Mapped[str] = mapped_column(String(100), nullable=False)
    subcategory: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    created_at: Mapped[str] = mapped_column(String(50), nullable=False)
    hit_count: Mapped[int] = mapped_column(Integer, default=1)


class JobModel(Base):
    """Async statement processing job with lease, retry, and DLQ state."""

    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    idempotency_key: Mapped[Optional[str]] = mapped_column(
        String(128), unique=True, index=True, nullable=True
    )
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    object_key: Mapped[str] = mapped_column(String(255), nullable=False)

    lane: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    stage_detail: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    webhook_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    webhook_secret: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    encrypted_password_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    statement_id: Mapped[Optional[str]] = mapped_column(String(36), index=True, nullable=True)

    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=4, nullable=False)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, index=True, nullable=True)

    lease_owner: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, index=True, nullable=True)
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    error_problem_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    failure_kind: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    webhook_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    webhook_attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    webhook_next_retry_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, index=True, nullable=True)

    ingest_latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    processing_latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now, nullable=False)
    completed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)

    events: Mapped[List["JobEventModel"]] = relationship(
        "JobEventModel",
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="JobEventModel.id",
    )
    deliveries: Mapped[List["WebhookDeliveryModel"]] = relationship(
        "WebhookDeliveryModel",
        back_populates="job",
        cascade="all, delete-orphan",
        order_by="WebhookDeliveryModel.created_at",
    )


class JobEventModel(Base):
    """Append-only job state timeline used for auditability and SSE catch-up."""

    __tablename__ = "job_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("jobs.id", ondelete="CASCADE"), index=True, nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    lane: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    worker_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now, nullable=False)

    job: Mapped["JobModel"] = relationship("JobModel", back_populates="events")


class OutboxEventModel(Base):
    """Transactional Outbox row committed atomically alongside job state transitions."""

    __tablename__ = "outbox_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    aggregate_type: Mapped[str] = mapped_column(String(32), nullable=False)
    aggregate_id: Mapped[str] = mapped_column(String(36), index=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    stream_name: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    published_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, index=True, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now, nullable=False)


class WebhookDeliveryModel(Base):
    """Full delivery attempt ledger for signed outbound webhooks."""

    __tablename__ = "webhook_deliveries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("jobs.id", ondelete="CASCADE"), index=True, nullable=False
    )
    endpoint_key: Mapped[str] = mapped_column(String(255), index=True, nullable=False)
    webhook_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    http_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    signature_header: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    request_payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    response_excerpt: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now, index=True, nullable=False)

    job: Mapped["JobModel"] = relationship("JobModel", back_populates="deliveries")


class WebhookCircuitBreakerModel(Base):
    """Per-endpoint circuit breaker isolation state."""

    __tablename__ = "webhook_circuit_breakers"

    endpoint_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    state: Mapped[str] = mapped_column(String(16), default="CLOSED", nullable=False)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_failures: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_successes: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_failure_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    opened_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    cooldown_until: Mapped[Optional[datetime]] = mapped_column(UTCDateTime, nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now, nullable=False)


class SandboxWebhookEventModel(Base):
    """Incoming deliveries captured by the built-in UI Webhook Receiver Sandbox."""

    __tablename__ = "sandbox_webhook_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    job_id: Mapped[Optional[str]] = mapped_column(String(36), index=True, nullable=True)
    headers_json: Mapped[str] = mapped_column(Text, nullable=False)
    raw_body: Mapped[str] = mapped_column(Text, nullable=False)
    parsed_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    signature_header: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    hmac_status: Mapped[str] = mapped_column(String(32), nullable=False)
    hmac_reason: Mapped[str] = mapped_column(String(255), nullable=False)
    simulated_http_status: Mapped[int] = mapped_column(Integer, nullable=False)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now, index=True, nullable=False)


class SandboxConfigModel(Base):
    """Shared configuration for the built-in Webhook Receiver Sandbox."""

    __tablename__ = "sandbox_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mode: Mapped[str] = mapped_column(String(32), default="healthy_200", nullable=False)
    signing_secret: Mapped[str] = mapped_column(
        String(255), default=settings.WEBHOOK_SIGNING_SECRET, nullable=False
    )
    delay_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now, nullable=False)


def init_db(retries: int = 10, delay_seconds: float = 1.0) -> None:
    """Initialize database tables with brief startup retry for PostgreSQL containers."""
    last_err: Optional[Exception] = None
    for attempt in range(max(1, retries)):
        try:
            Base.metadata.create_all(bind=engine)
            return
        except Exception as exc:
            last_err = exc
            if IS_SQLITE or attempt == retries - 1:
                raise
            time.sleep(delay_seconds)
    if last_err:
        raise last_err
