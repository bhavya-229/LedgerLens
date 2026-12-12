# LedgerLens — Bank Statement Processing & Classification System
### Privacy-Centric Document-AI, Distributed Async Ingestion & Non-LLM Transaction Intelligence — Australia, UK & India

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.110%2B-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![Redis Streams](https://img.shields.io/badge/Redis-7_Streams-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![MinIO](https://img.shields.io/badge/MinIO-S3_Storage-C72E49?logo=minio&logoColor=white)](https://min.io/)
[![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)](https://react.dev/)
[![TypeScript](https://img.shields.io/badge/TypeScript-Strict-3178C6?logo=typescript&logoColor=white)](https://www.typescriptlang.org/)
[![Tailwind CSS](https://img.shields.io/badge/Tailwind_CSS-4.0-06B6D4?logo=tailwindcss&logoColor=white)](https://tailwindcss.com/)
[![Scikit-Learn](https://img.shields.io/badge/Scikit--Learn-1.4%2B-F7931E?logo=scikitlearn&logoColor=white)](https://scikit-learn.org/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

A production-grade, privacy-centric Document-AI web application and distributed async processing system engineered to ingest, extract, reconcile, and classify bank statements across diverse layouts without external cloud dependencies or LLMs.

Prioritized for **Australia (CommBank, Westpac, ANZ)** and the **United Kingdom (Barclays, HSBC, NatWest)** with country-aware support for **India (SBI, HDFC)**, LedgerLens supports both **instant synchronous review** (`/api/v1/statements`) and a **100% locally runnable distributed async pipeline** (`/v1/jobs`) powered by PostgreSQL, MinIO, Redis Streams, dual-lane worker pools, a crash-recovery lease reaper, Dead-Letter Queue (DLQ) replay, Stripe-style HMAC-signed webhooks, and an interactive SSE Monitor + Webhook Receiver Sandbox UI.

---

## Architecture Overview

### 1. Distributed Async Ingestion, Dual-Lane Workers & Webhook Pipeline

```mermaid
flowchart LR
    UI["React 19 Monitor UI<br/>(SSE + Webhook Sandbox)"] -->|"POST /v1/jobs<br/>Multipart PDF + Idempotency-Key"| GW["FastAPI Ingestion Gateway<br/>(202 Accepted)"]
    GW -->|"Single-Pass Stream + SHA-256"| S3[("MinIO S3<br/>ledgerlens-pdfs")]
    GW -->|"Single ACID Tx:<br/>jobs (QUEUED) + outbox_events"| PG[("PostgreSQL 16")]
    PG -->|"FOR UPDATE SKIP LOCKED"| RELAY["Outbox Relay<br/>(QUEUED -> STORED)"]
    RELAY -->|"XADD (O(1) Lane Router)"| RFAST["Redis Stream<br/>jobs:fast_digital"]
    RELAY -->|"XADD (O(1) Lane Router)"| ROCR["Redis Stream<br/>jobs:heavy_ocr"]
    RFAST --> WFAST["Fast Digital Worker<br/>(Native pdfplumber + Lease Heartbeat)"]
    WFAST -->|"Scanned Pages Detected"| ROCR
    ROCR --> WOCR["Heavy OCR Worker<br/>(CLAHE + Tesseract 5 + Lease Heartbeat)"]
    WFAST -->|"Permanent Failure -> DLQ"| DLQ["DLQ + RFC 7807<br/>(1-Click Replay)"]
    WOCR -->|"Transient -> 2s/8s/32s Backoff"| REAP["Lease Reaper & Retry Scheduler<br/>(XAUTOCLAIM + Expired Leases)"]
    REAP --> RELAY
    WFAST -->|"Reconciled + Outbox Webhook"| PG
    WOCR -->|"Reconciled + Outbox Webhook"| PG
    RELAY -->|"XADD webhooks:dispatch"| RWH["Redis Stream<br/>webhooks:dispatch"]
    RWH --> WHD["Signed Webhook Dispatcher<br/>(X-Signature HMAC-SHA256 + Circuit Breaker)"]
    WHD -->|"POST + Delivery Ledger"| SB["Customer Endpoint /<br/>Built-in UI Webhook Sandbox"]
    RELAY -.->|"Redis Pub/Sub"| SSE["SSE /v1/jobs/{id}/events"]
    WFAST -.->|"Redis Pub/Sub"| SSE
    WOCR -.->|"Redis Pub/Sub"| SSE
    WHD -.->|"Redis Pub/Sub"| SSE
    SSE -.-> UI
```

### 2. Core Document-AI Extraction & Classification Pipeline

```mermaid
flowchart TD
    subgraph Intake ["1. Intake & Security"]
        A["PDF Upload / MinIO Object"] --> B["Header & Magic Byte Verification (%PDF-)"]
        B --> C{"Encrypted / Locked?"}
        C -->|Yes, Bad/Missing Key| D["RFC 7807 401 / DLQ PDF_ENCRYPTED_BAD_KEY"]
        C -->|Unlocked / Valid Key| F["Security Scan (Malicious JS / Launch Actions)"]
    end

    subgraph Inspection ["2. Page-Level Inspection"]
        F --> G["Per-Page Analyzer"]
        G -->|Extractable Fonts| H["Native Text Engine (pdfplumber)"]
        G -->|Raster Scan / Corrupted CIDs| I["Computer Vision OCR (CLAHE + Tesseract 5)"]
        H --> J["Normalized Spatial Geometry Stream [0, 1]"]
        I --> J
    end

    subgraph Layout ["3. Layout & Reconstruction"]
        J --> K["Fuzzy Header Discovery & Column Bounds"]
        K --> L["Spatial Token De-Concatenation (Regex + Coordinate Split)"]
        L --> M["Multiline Narration Continuation Stitching"]
    end

    subgraph Validation ["4. Mathematical Reconciliation"]
        M --> N["Running Balance Verification: B(t-1) - Debit + Credit = B(t)"]
        N --> O{"Discrepancy Detected?"}
        O -->|Inverted Columns| P["Bounded Auto-Repair: Swapped Dr/Cr"]
        O -->|Merged / Missing Amount| Q["Hypothesis 2: Delta Deduction from Narration"]
        O -->|Unresolved| R["Flag: BALANCE_MISMATCH / MISSING_ROW"]
        P --> S["Audit Quality Scoring [0 - 100%]"]
        Q --> S
        R --> S
    end

    subgraph Intelligence ["5. Non-LLM Hybrid Classification"]
        S --> T0["Active Learning Memory (user_rules DB)"]
        T0 -->|Cache Miss| T["Deterministic Heuristic Rules Engine (>= 0.80)"]
        T -->|No Rule Match| U["Sub-word Char + Word n-gram FeatureUnion (>= 1.80x margin)"]
        U -->|Ambiguous / Low Margin| V["Human-in-the-Loop Review Queue"]
        V -->|User Reclassifies| T0
    end

    subgraph Presentation ["6. Presentation & Delivery"]
        T --> W["Interactive Review Workspace (React 19)"]
        U --> W
        V --> W
        W --> X["Formula-Sanitized CSV (UTF-8 BOM)"]
        W --> Y["Multi-Tab Styled Excel (.xlsx)"]
    end
```

---

## Core Engineering Principles

### 1. Zero-LLM & Fully Local Processing
- **Predictable & Reproducible**: Transaction classification runs deterministically using a prioritized rule engine (regex merchant normalization) combined with a calibrated `scikit-learn` Logistic Regression classifier powered by `FeatureUnion` (word n-grams `(1, 2)` + sub-word character n-grams `(3, 5)`).
- **Active Learning Feedback Loop**: User manual corrections in the UI persist directly to `user_rules` (PostgreSQL in Docker Compose, SQLite WAL locally) and immediately apply to all future statements with `1.0` confidence and `MANUAL` provenance.
- **Privacy & Cost**: Zero external cloud APIs, zero third-party data leaks, zero tokens billed per page. Financial data never leaves your Docker/local environment.

### 2. Strict Monetary Arithmetic & Truth-Preserving Auditability
- Floating-point representations (`0.1 + 0.2 != 0.3`) are banned from financial logic; Python `Decimal` is used across all extraction, reconciliation, and export calculations.
- The system **never fabricates data** and retains untouched raw values (`raw_debit`, `raw_credit`, `raw_balance`, `flags`).

### 3. Reliable Distributed Execution Guarantees
- **Zero Phantom Jobs (Transactional Outbox)**: `POST /v1/jobs` streams the PDF to MinIO, computes SHA-256 in a single pass, enforces `Idempotency-Key` uniqueness, and commits both `jobs (QUEUED)` and `outbox_events` in one PostgreSQL transaction before `outbox-relay` publishes to Redis Streams using `SELECT ... FOR UPDATE SKIP LOCKED`.
- **Dual-Lane Isolation**: `jobs:fast_digital` and `jobs:heavy_ocr` run on separate worker pools so multi-page Tesseract OCR never causes head-of-line blocking for small native PDFs. If `worker-fast` detects scanned/hybrid pages, it promotes the job to `jobs:heavy_ocr` without consuming retry budget.
- **Lease Heartbeat, Fencing & Crash Reaper**: Active workers extend a 30s visibility lease every 5s and verify lease ownership before committing `RECONCILED`. If a worker crashes mid-OCR, `reaper` reclaims expired leases and clears stale Redis PEL entries (`XAUTOCLAIM`).
- **Smart Retry vs. Immediate DLQ**: Transient failures retry with exponential backoff + jitter (`2s → 8s → 32s`). Permanent failures (`PDF_ENCRYPTED_BAD_KEY`, `NOT_A_PDF` / corrupt `%PDF-` header, `TOO_MANY_PAGES`, `NO_TRANSACTIONS_FOUND`) skip retries immediately and move to `DLQ` with RFC 7807 Problem Details and 1-click `POST /v1/jobs/{id}/replay`.
- **Stripe-Style Signed Webhooks & Circuit Breakers**: `webhook-dispatcher` signs payloads with `X-Signature: t=<unix>,v1=<hmac_sha256>`, enforces replay tolerance (`300s`), records every attempt (`http_status`, `latency_ms`, `next_retry_at`) in `webhook_deliveries`, and isolates failing endpoints via per-endpoint `CLOSED → OPEN → HALF_OPEN` circuit breakers.

---

## Key Capabilities & Edge-Case Catalog

| Challenge / Edge Case | Engineering Solution | Traceability |
| :--- | :--- | :--- |
| **Async Ingestion & Idempotency** | `POST /v1/jobs` returns `202 Accepted` after single-pass MinIO streaming + SHA-256 + atomic Outbox commit; duplicate `Idempotency-Key` replays return the original job, while payload mismatches return `409 IDEMPOTENCY_CONFLICT`. | [`app/api/v1/jobs.py`](backend/app/api/v1/jobs.py), [`app/core/jobs_repo.py`](backend/app/core/jobs_repo.py) |
| **Head-of-Line Blocking & Crash Recovery** | Dual-lane Redis Streams (`fast_digital` / `heavy_ocr`) with automatic worker promotion, 5s lease heartbeat, fencing checks, and `reaper` crash recovery. | [`app/workers/pdf_worker.py`](backend/app/workers/pdf_worker.py), [`app/workers/reaper.py`](backend/app/workers/reaper.py) |
| **Permanent DLQ & 1-Click Replay** | Corrupt `%PDF-` headers and `PDF_ENCRYPTED_BAD_KEY` skip retries straight to `DLQ` with RFC 7807 diagnostics and `POST /v1/jobs/{id}/replay` (accepting optional corrected password). | [`app/workers/pdf_worker.py`](backend/app/workers/pdf_worker.py), [`JobStepper.tsx`](frontend/src/components/JobStepper.tsx) |
| **Signed Webhooks & Tenant Isolation** | `X-Signature: t=<unix>,v1=<hmac>` signing, delivery attempt ledger, and per-endpoint circuit breakers so one dead webhook URL never stalls healthy endpoints. | [`app/workers/webhook_dispatcher.py`](backend/app/workers/webhook_dispatcher.py), [`app/core/security.py`](backend/app/core/security.py) |
| **Built-In Webhook Sandbox & Live SSE** | In-app receiver verifies HMAC (`Valid` / `Tampered` / `Replay Expired`) and simulates `200 OK`, `500 Failure`, `Timeout`, and body tampering alongside real-time `EventSource` job steppers. | [`app/api/v1/sandbox.py`](backend/app/api/v1/sandbox.py), [`AsyncMonitor.tsx`](frontend/src/components/AsyncMonitor.tsx) |
| **Password-Protected PDFs (Sync & Async)** | In-memory `pikepdf` decryption (`401 PDF_ENCRYPTED` / `WRONG_PASSWORD` on sync upload; HMAC-sealed transit token + `PDF_ENCRYPTED_BAD_KEY` DLQ replay on async jobs). | [`app/pipeline/runner.py`](backend/app/pipeline/runner.py), [`app/core/security.py`](backend/app/core/security.py) |
| **Glued Columns & Swallowed Amounts** | Regex coordinate splitting (`r"^([A-Za-z]+)(\d+\.\d{2})$"`) and reconciliation delta deduction (`INFERRED_AMOUNT`, `REPAIRED_DIRECTION`). | [`app/pipeline/layout/row_builder.py`](backend/app/pipeline/layout/row_builder.py), [`reconcile.py`](backend/app/pipeline/validate/reconcile.py) |
| **Spreadsheet Formula Injection** | Neutralizes CSV/Excel cells starting with `=`, `+`, `-`, or `@` with a leading apostrophe (`'`). | [`app/export/csv_exporter.py`](backend/app/export/csv_exporter.py), [`xlsx_exporter.py`](backend/app/export/xlsx_exporter.py) |

---

## Geographic & Banking Support

```
├── Australia (Primary)
│   ├── Currency: AUD ($) | Identifiers: BSB (XXX-XXX) & Account Number
│   ├── Payment Rails: PayID, Osko, EFTPOS, Direct Debit
│   └── Profiles: Commonwealth Bank of Australia (CBA), Westpac, ANZ
│
├── United Kingdom (Primary)
│   ├── Currency: GBP (£) | Identifiers: Sort Code (XX-XX-XX) & Account Number
│   ├── Payment Rails: BACS, Faster Payments, Direct Debit, CHAPS
│   └── Profiles: Barclays, HSBC, NatWest
│
└── India (Country-Aware)
    ├── Currency: INR (₹) | Identifiers: IFSC Code & Account Number
    ├── Payment Rails: UPI, NEFT, RTGS, IMPS, NACH MF
    └── Profiles: State Bank of India (SBI), HDFC Bank
```

---

## Technology Stack

### Backend & Distributed Infrastructure
- **API & Workers**: Python 3.11+, FastAPI, Uvicorn, Pydantic v2, `httpx`
- **Database & Storage**: PostgreSQL 16 (`psycopg`), SQLAlchemy 2 (with SQLite WAL local fallback), MinIO S3 (`boto3`)
- **Queue & Real-Time Bus**: Redis 7 Streams (`XREADGROUP`, `XAUTOCLAIM`), Redis Pub/Sub, Server-Sent Events (SSE)
- **PDF & Document AI**: `pdfplumber`, `pdfminer.six`, `pypdfium2`, `pikepdf`, `pytesseract` (Tesseract 5), `opencv-python-headless`, `NumPy`, `Pillow`
- **NLP, Classification & Export**: `RapidFuzz`, `scikit-learn` (TF-IDF `FeatureUnion` + Logistic Regression), `joblib`, `XlsxWriter`
- **Testing**: `pytest`, `ReportLab`, `openpyxl`

### Frontend
- **Framework**: React 19, TypeScript, Vite 8
- **Styling & UI**: Tailwind CSS v4, Lucide React
- **Live Telemetry**: Native `EventSource` SSE client (`AsyncMonitor`, `JobStepper`, `WebhookSandboxPanel`)

---

## Quick Evaluation Walkthrough

### Option 1: Distributed Async Monitor & Webhook Sandbox (Docker Compose)
1. Start the full 11-service stack: `docker compose up --build`.
2. Open **[http://localhost:5173](http://localhost:5173)** and click **"Async Monitor & Sandbox"** in the header.
3. Click **"CommBank Digital (fast_digital)"** or **"AU 100 Scanned OCR (heavy_ocr)"**:
   - Watch `202 Accepted` latency, SHA-256, and live SSE progression through `QUEUED → STORED → EXTRACTING → RECONCILED → WEBHOOK_DELIVERED`.
   - Inspect the signed payload (`X-Signature: t=...,v1=...`) and **`HMAC Valid`** badge in the **Built-In Webhook Receiver Sandbox**, or click **"Open Statement Workspace"** to review transactions and export CSV/XLSX.
4. **Test Permanent DLQ + 1-Click Replay**:
   - Click **"Encrypted Bad Key (→ DLQ)"** or **"Corrupt %PDF- Header (→ DLQ)"** to watch immediate DLQ routing with RFC 7807 diagnostics.
   - Enter `befree2026` on the encrypted DLQ card and click **"1-Click Replay Job"** to recover and complete processing.
5. **Test Circuit Breakers & Payload Tampering**:
   - Switch Sandbox Simulator mode to **"Force 500 Error"** and enqueue 3+ jobs to watch exponential retries and the per-endpoint circuit breaker transition to **`OPEN`**.
   - Click **"Simulate Payload Tamper"** on any captured webhook event to verify HMAC rejection (`TAMPERED`).

### Option 2: Instant Synchronous Workspace
1. On the main workspace, click **"Run in App"** on any sample card (or drag & drop a PDF).
2. Test **Encrypted CommBank** with password `befree2026` via the `PasswordDialog` modal.
3. Edit any transaction category to test **Active Learning** (`user_rules`) and export formula-safe CSV or multi-sheet Excel (`.xlsx`).

---

## Getting Started & Execution Instructions

### Option A: Full Distributed Stack with Docker Compose (Recommended)

```bash
git clone https://github.com/bhavya-229/LedgerLens.git
cd LedgerLens
docker compose up --build
```

- **Frontend App & Async Monitor**: [http://localhost:5173](http://localhost:5173)
- **FastAPI OpenAPI Swagger**: [http://localhost:8000/api/docs](http://localhost:8000/api/docs)
- **MinIO Console**: [http://localhost:9001](http://localhost:9001) (`minioadmin` / `minioadmin`)
- **Backend Health Check**: [http://localhost:8000/api/v1/health](http://localhost:8000/api/v1/health)

*To test worker crash recovery mid-OCR:*
```bash
docker compose kill worker-ocr
# reaper automatically reclaims the expired lease and re-queues the job
docker compose start worker-ocr
```

### Option B: Running Locally (SQLite + Sync API + Unit Tests)

**Backend (Windows PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e "backend[dev]"
python backend/run_dev.py
```

**Frontend (new terminal):**
```bash
cd frontend
npm install
npm run dev
```

*(Note: running the background async workers outside Docker requires local Redis, PostgreSQL/SQLite, and MinIO or `OBJECT_STORE_MODE=local`.)*

---

## Automated Test Suite (45 Tests)

```bash
# Run full unit + integration + async pipeline test suite
pytest backend/tests -v

# Frontend lint & production build
cd frontend && npm run lint && npm run build
```

### Test Coverage Highlights:
- `test_async_pipeline.py` (7 tests): `202` gateway + `Idempotency-Key` replay/conflict, transactional outbox relay, dual-lane routing + scanned auto-reroute to `heavy_ocr`, stale lease reaper crash recovery, `2s → 8s → 32s` transient backoff vs. immediate permanent DLQ + 1-click replay, Stripe HMAC signing/replay tolerance, webhook delivery ledger + per-endpoint circuit breaker isolation, and SSE wire stream.
- `test_api.py` (4 tests): End-to-end synchronous upload, encrypted 401 lifecycle, category patch, CSV/XLSX export.
- `test_classifier.py` (9 tests): Rules engine, `FeatureUnion` ML, active learning memory, LRU cache, Indian UPI statements.
- `test_intake.py` (6 tests), `test_pdf_type.py` (4 tests), `test_extraction.py` (5 tests), `test_parsing.py` (4 tests), `test_reconcile.py` (3 tests), `test_export.py` (3 tests).

---

## REST & SSE API Specification

### Async Jobs, DLQ, Circuit Breakers & Webhook Sandbox (`/v1/*`)
| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `POST` | `/v1/jobs` | Async PDF intake (`202 Accepted`); accepts multipart `file`, `Idempotency-Key`, `webhook_url`, optional `password`. |
| `POST` | `/v1/jobs/samples/{key}` | Launch pre-bundled sample (`cba`, `au100`, etc.) or DLQ demo (`bad_key`, `corrupt_header`). |
| `GET` | `/v1/jobs` | List async jobs (filterable by `status` and `lane`). |
| `GET` | `/v1/jobs/metrics` | Live Redis Stream depths (`fast_digital`, `heavy_ocr`, `webhooks`) and status breakdown. |
| `GET` | `/v1/jobs/events` | Global Server-Sent Events stream for real-time monitor updates. |
| `GET` | `/v1/jobs/{job_id}` | Full job details, state timeline, RFC 7807 DLQ diagnostics, and webhook delivery ledger. |
| `GET` | `/v1/jobs/{job_id}/events` | Per-job SSE stream with snapshot + DB catch-up (`Last-Event-ID`). |
| `POST` | `/v1/jobs/{job_id}/replay` | 1-click DLQ replay (`202 Accepted`), accepting optional corrected `password` / `webhook_url`. |
| `POST` | `/v1/jobs/{job_id}/webhook/retry` | Manually trigger webhook redelivery for a reconciled job. |
| `GET` | `/v1/webhooks/circuit-breakers` | Inspect per-endpoint webhook circuit breaker states (`CLOSED`, `OPEN`, `HALF_OPEN`). |
| `POST` | `/v1/webhooks/circuit-breakers/reset` | Reset circuit breaker state(s) to `CLOSED`. |
| `POST` | `/v1/sandbox/webhook` | Built-in signed webhook receiver verifying `X-Signature` HMAC & simulating failure modes. |
| `GET` / `PUT` | `/v1/sandbox/state`, `/v1/sandbox/mode` | Read captured sandbox deliveries or switch mode (`healthy_200`, `fail_500`, `timeout`, `tamper_verify`). |
| `POST` | `/v1/sandbox/verify` | Verify or tamper-test raw JSON payload + `X-Signature` header. |
| `GET` | `/v1/sandbox/events` | SSE stream for real-time Sandbox webhook arrivals. |

### Synchronous Statement & Export API (`/api/v1/*`)
| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/api/v1/health`, `/api/v1/ready` | Service health & readiness probes. |
| `POST` | `/api/v1/statements` | Synchronous upload & process statement PDF (`201 Created`). |
| `GET` | `/api/v1/statements`, `/api/v1/statements/{id}` | List or retrieve processed statement records. |
| `PATCH` | `/api/v1/statements/{id}/transactions/{tx_id}` | Update transaction category and persist active-learning rule. |
| `GET` | `/api/v1/statements/{id}/export/csv` | Download formula-safe CSV (UTF-8 BOM). |
| `GET` | `/api/v1/statements/{id}/export/xlsx` | Download styled multi-sheet Excel workbook. |
| `POST` / `GET` | `/api/v1/statements/samples/{key}` | Run or download bundled fixture PDFs. |

---

## Project Structure

```
LedgerLens/
├── backend/
│   ├── app/
│   │   ├── api/v1/
│   │   │   ├── jobs.py             # /v1/jobs, SSE streams, DLQ replay & circuit breaker APIs
│   │   │   ├── sandbox.py          # /v1/sandbox built-in HMAC receiver & simulator
│   │   │   └── statements.py       # /api/v1/statements sync processing, review & export APIs
│   │   ├── classification/         # Non-LLM classifier (rules engine, FeatureUnion ML)
│   │   ├── core/
│   │   │   ├── database.py         # Dual-mode PostgreSQL / SQLite ORM & outbox/job models
│   │   │   ├── jobs_repo.py        # Transactional job/outbox repository & backoff helpers
│   │   │   ├── object_store.py     # MinIO S3 streaming client + local fallback
│   │   │   ├── queue.py            # Redis Streams & Pub/Sub SSE broker + test double
│   │   │   ├── security.py         # Stripe HMAC-SHA256 signing/verify & sealed passwords
│   │   │   └── storage.py          # Statement & active learning user_rules repository
│   │   ├── export/                 # Formula-safe CSV & XLSX export engines
│   │   ├── pipeline/
│   │   │   ├── lane_router.py      # O(1) fast_digital vs heavy_ocr intake router
│   │   │   ├── runner.py           # Shared extraction, OCR, reconciliation & ML runner
│   │   │   ├── bank_profiles/      # Bank layout profiles (AU CBA, UK Barclays, Generic)
│   │   │   ├── layout/             # Spatial table detector & multiline row builder
│   │   │   ├── ocr/                # OpenCV CLAHE preprocessing & Tesseract engine
│   │   │   ├── parse/              # Dates, amounts, and account metadata parsers
│   │   │   └── validate/           # Running balance reconciler & auto-repair logic
│   │   ├── workers/
│   │   │   ├── outbox_relay.py     # Transactional outbox -> Redis Streams relay
│   │   │   ├── pdf_worker.py       # Dual-lane worker pool + lease heartbeat + DLQ
│   │   │   ├── reaper.py           # Expired lease recovery & delayed retry scheduler
│   │   │   └── webhook_dispatcher.py # Signed webhook delivery + per-endpoint circuit breaker
│   │   ├── schemas/                # Transaction & async job Pydantic contracts
│   │   ├── errors.py               # RFC 7807 problem+json error catalog
│   │   └── main.py                 # FastAPI application factory
│   ├── scripts/
│   │   ├── generate_documentation_pdf.py
│   │   └── make_fixtures.py
│   └── tests/                      # 45 unit, API & async pipeline pytest tests
│
├── frontend/
│   ├── src/
│   │   ├── components/
│   │   │   ├── AsyncMonitor.tsx    # Real-time SSE queue monitor & job submission card
│   │   │   ├── JobStepper.tsx      # 5-step progress stepper & DLQ RFC 7807 replay panel
│   │   │   ├── WebhookSandboxPanel.tsx # Built-in HMAC receiver, ledger & circuit breakers
│   │   │   ├── FileUpload.tsx      # Sync drag-and-drop dropzone & demo fixture bar
│   │   │   ├── Header.tsx          # Navigation header & Async Monitor switcher
│   │   │   ├── StatementOverview.tsx # Statement review, analytics & export workspace
│   │   │   └── ...
│   │   ├── lib/
│   │   │   ├── api.ts              # Sync statement API client
│   │   │   └── asyncApi.ts         # /v1 async jobs, SSE & sandbox API client
│   │   └── types/index.ts          # TypeScript domain & async job types
│   ├── Dockerfile                  # Nginx build with SSE proxy_buffering off on /v1/
│   └── vite.config.ts              # Vite dev server proxy for /api and /v1
│
├── data/
│   ├── samples/                    # Pre-generated synthetic PDF statements
│   └── uploads/                    # Local temporary processing storage (.gitkeep)
├── docs/                           # Architecture specs, ADRs & PDF documentation
├── docker-compose.yml              # 11-service local distributed stack
└── README.md
