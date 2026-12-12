# System Architecture & Technical Specifications

## 1. Core Extraction & Classification Pipeline

The document processing core converts raw, heterogeneous bank statement PDFs into mathematically validated, categorized accounting tables without LLMs or cloud APIs.

```mermaid
flowchart TD
    A["PDF Input (Sync /api/v1/statements or MinIO Job)"] --> B["Intake & Security Validation<br/>(Magic bytes, size cap, pikepdf scan)"]
    B --> C["Page-Level Type Detection<br/>(Text density, image area, (cid:N) ratio)"]
    C -->|DIGITAL Page| D["Native Text Extraction<br/>(pdfplumber / pdfminer.six)"]
    C -->|SCANNED Page| E["OCR Pipeline<br/>(pypdfium2 300 DPI + OpenCV + Tesseract)"]
    D --> F["Unified Word Stream<br/>(Normalized [0, 1] coordinates)"]
    E --> F
    F --> G["Line Clustering & Header Discovery<br/>(Fuzzy RapidFuzz synonym matching)"]
    G --> H["Table Reconstruction<br/>(Row grouping + multiline narrations)"]
    H --> I["Normalization<br/>(AU/UK/IN dates + Python Decimal amounts)"]
    I --> J["Mathematical Balance Validation<br/>(Running balance verification & auto-repair)"]
    J --> K["Non-LLM Hybrid Classification<br/>(Active Learning -> Rules -> Calibrated ML -> Review)"]
    K --> L["Interactive Review UI<br/>(React 19 + Vite + Tailwind review grid)"]
    L --> M["Export Engine<br/>(CSV with BOM + Styled XLSX with formula defense)"]
```

---

## 2. Distributed Async Ingestion, Dual-Lane Queues & Signed Webhooks (`/v1/*`)

For high-throughput local and multi-worker execution via `docker-compose.yml`, LedgerLens runs an event-driven architecture backed by **PostgreSQL 16**, **MinIO (S3)**, and **Redis 7 Streams**:

```mermaid
sequenceDiagram
    participant UI as React Monitor (SSE)
    participant API as FastAPI Gateway (/v1/jobs)
    participant S3 as MinIO S3
    participant DB as PostgreSQL (ACID)
    participant Relay as Outbox Relay
    participant Redis as Redis Streams
    participant Worker as fast_digital / heavy_ocr Worker
    participant Reaper as Lease Reaper
    participant WH as Webhook Dispatcher
    participant SB as Receiver / Built-in Sandbox

    UI->>API: POST /v1/jobs (multipart PDF + Idempotency-Key + webhook_url)
    API->>S3: Stream PDF bytes + compute SHA-256
    API->>DB: Single TX: INSERT jobs(QUEUED) + job_events + outbox_events
    API-->>UI: 202 Accepted (X-Ingest-Latency-Ms)
    Relay->>DB: SELECT ... FROM outbox_events FOR UPDATE SKIP LOCKED
    Relay->>Redis: XADD jobs:fast_digital | jobs:heavy_ocr
    Relay->>DB: UPDATE jobs SET status='STORED'
    Worker->>Redis: XREADGROUP
    Worker->>DB: Acquire 30s visibility lease (status='EXTRACTING', 5s heartbeat)
    Worker->>S3: Download PDF
    alt Scanned pages found on fast_digital
        Worker->>DB: Reroute to heavy_ocr + OutboxEvent (no retry penalty)
    else Permanent error (NOT_A_PDF / PDF_ENCRYPTED_BAD_KEY)
        Worker->>DB: Move immediately to DLQ + RFC 7807 details
    else Transient error (storage blip / timeout)
        Worker->>DB: Schedule retry (2s -> 8s -> 32s + jitter)
    else Worker crash (lease expired)
        Reaper->>DB: Reclaim expired lease & re-enqueue via Outbox
    else Extraction & Reconciliation Success
        Worker->>DB: Fencing check (lease_owner match) + Save Statement + RECONCILED + Outbox(WEBHOOK_DISPATCH)
    end
    Relay->>Redis: XADD webhooks:dispatch
    WH->>DB: Check per-endpoint Circuit Breaker (CLOSED / OPEN / HALF_OPEN)
    WH->>SB: POST JSON + X-Signature: t=<unix>,v1=<hmac_sha256>
    WH->>DB: Record webhook_deliveries ledger + update job WEBHOOK_DELIVERED
    WH-->>UI: SSE event via Redis Pub/Sub
```

---

## 3. Component Specifications

### 3.1 Backend (`FastAPI + Python 3.11+`)
- **Intake & Lane Routing (`app/pipeline/intake.py`, `app/pipeline/lane_router.py`)**: Sync path validates `%PDF-` magic bytes and structure upfront; async `POST /v1/jobs` streams bytes in one pass to MinIO (`app/core/object_store.py`), routes via fast byte heuristics (`fast_digital` vs. `heavy_ocr`), and enforces `Idempotency-Key` SHA-256 checks.
- **Database & Transactional Outbox (`app/core/database.py`, `app/core/jobs_repo.py`)**: Dual-dialect SQLAlchemy 2 models supporting PostgreSQL 16 in Docker Compose and SQLite WAL for local unit tests. Guarantees atomic job creation and outbox insertion without phantom queue messages.
- **Workers & Reaper (`app/workers/`)**:
  - `outbox_relay.py`: Polls `outbox_events` with `SKIP LOCKED` and publishes to Redis Streams.
  - `pdf_worker.py`: Dual-lane workers executing `app/pipeline/runner.py` under a renewable 30s visibility lease and commit fencing check, routing permanent errors straight to DLQ (`POST /v1/jobs/{id}/replay`).
  - `reaper.py`: Reclaims crashed worker leases, cleans Redis PEL via `XAUTOCLAIM`, and triggers due job/webhook retries.
  - `webhook_dispatcher.py`: Signs payloads (`app/core/security.py`), maintains `webhook_deliveries`, and enforces per-endpoint circuit breakers.
- **Shared Pipeline Core (`app/pipeline/runner.py`, `pdf_type.py`, `native_extract.py`, `ocr/`, `layout/`, `validate/reconcile.py`, `classification/`, `export/`)**: Deterministic `Decimal` reconciliation, active learning `user_rules`, `FeatureUnion` ML, and formula-safe CSV/XLSX exports.

### 3.2 Frontend (`React 19 + TypeScript + Vite + Tailwind CSS v4`)
- **Statement Workspace**: Drag-and-drop upload, KPI cards, balance proof ledger, interactive review table with active-learning category edits, and CSV/XLSX downloads.
- **Async Monitor & Webhook Sandbox (`AsyncMonitor.tsx`, `JobStepper.tsx`, `WebhookSandboxPanel.tsx`)**: Real-time SSE (`EventSource`) 5-step pipeline stepper (`QUEUED → STORED → EXTRACTING → RECONCILED → WEBHOOK_DELIVERED`), DLQ RFC 7807 diagnostics + 1-click replay, per-endpoint circuit breaker monitor, delivery attempt ledger, and built-in HMAC-verifying Webhook Receiver Sandbox.
