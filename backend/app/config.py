"""Application configuration settings."""

import os
from pathlib import Path
from typing import List
from pydantic_settings import BaseSettings, SettingsConfigDict

_base_dir = Path(__file__).resolve().parent.parent.parent
_default_data_dir = Path(os.environ.get("DATA_DIR", str(_base_dir / "data")))


class Settings(BaseSettings):
    """Core application settings with environment variable overrides."""

    PROJECT_NAME: str = "LedgerLens — Bank Statement Processor"
    VERSION: str = "1.0.0"
    API_V1_PREFIX: str = "/api/v1"

    # Security & Storage
    SECRET_KEY: str = "development-insecure-secret-key-change-in-production"
    DATA_DIR: Path = _default_data_dir
    UPLOAD_DIR: Path = _default_data_dir / "uploads"
    DATABASE_URL: str | None = None
    RETENTION_HOURS: int = 24
    AUTH_MODE: str = "none"  # "none" or "apikey"
    API_KEY: str = ""

    # MinIO / S3 Object Storage
    OBJECT_STORE_MODE: str = "s3"  # "s3" or "local"
    S3_ENDPOINT_URL: str = "http://localhost:9000"
    S3_ACCESS_KEY: str = "minioadmin"
    S3_SECRET_KEY: str = "minioadmin"
    S3_BUCKET: str = "ledgerlens-pdfs"
    S3_REGION: str = "us-east-1"

    # Redis Streams & Distributed Workers
    REDIS_URL: str = "redis://localhost:6379/0"
    STREAM_FAST_DIGITAL: str = "jobs:fast_digital"
    STREAM_HEAVY_OCR: str = "jobs:heavy_ocr"
    STREAM_WEBHOOKS: str = "webhooks:dispatch"
    CONSUMER_GROUP_FAST: str = "cg_fast_digital"
    CONSUMER_GROUP_OCR: str = "cg_heavy_ocr"
    CONSUMER_GROUP_WEBHOOKS: str = "cg_webhooks"
    WORKER_LEASE_SECONDS: int = 30
    WORKER_HEARTBEAT_INTERVAL_SECONDS: int = 5
    REAPER_POLL_INTERVAL_SECONDS: float = 2.0
    OUTBOX_POLL_INTERVAL_SECONDS: float = 0.25
    JOB_MAX_ATTEMPTS: int = 4
    FAST_LANE_MAX_BYTES: int = 1_500_000

    # Webhooks & Circuit Breaker
    WEBHOOK_SIGNING_SECRET: str = "whsec_ledgerlens_local_dev_secret_2026"
    WEBHOOK_MAX_ATTEMPTS: int = 4
    WEBHOOK_TIMEOUT_SECONDS: float = 5.0
    WEBHOOK_CB_FAILURE_THRESHOLD: int = 3
    WEBHOOK_CB_COOLDOWN_SECONDS: int = 30
    WEBHOOK_REPLAY_TOLERANCE_SECONDS: int = 300
    WEBHOOK_ALLOW_LOCAL: bool = True
    SANDBOX_WEBHOOK_URL: str = "http://127.0.0.1:8000/v1/sandbox/webhook"

    # Upload Limits
    MAX_UPLOAD_MB: int = 25
    MAX_PAGES: int = 200
    MAX_BATCH_FILES: int = 10

    # OCR Settings
    OCR_DPI: int = 300
    OCR_LANGS: str = "eng"
    OCR_TIMEOUT_SECONDS_PER_PAGE: int = 30

    # Classification Thresholds
    RULE_CONF_THRESHOLD: float = 0.80
    ML_CONF_THRESHOLD: float = 0.40
    ML_MIN_PROB_THRESHOLD: float = 0.22
    ML_MIN_MARGIN_RATIO: float = 1.80

    # CORS (allow wildcard in production for cloud deployment)
    CORS_ORIGINS: List[str] = [
        "*",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
    ]

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()

# Ensure critical directories exist
settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
settings.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
