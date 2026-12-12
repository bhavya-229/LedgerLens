# Architectural Decision Records (ADRs)

- **ADR-001: Geographic Priority Alignment (Australia & UK)**
  - *Context*: The original assessment specification leaned on Indian banking defaults (INR, IFSC, paise).
  - *Decision*: Shift primary focus to Australia (AUD, BSB, PayID/Osko) and the United Kingdom (GBP, Sort Code, BACS/Faster Payments), treating India as secondary and country-aware.
  - *Consequence*: Decoupled core numeric and schema models from hardcoded Indian conventions; all identifiers are polymorphic.

- **ADR-002: Zero-LLM Deterministic & Classical ML Pipeline**
  - *Context*: Privacy, reproducibility, processing speed, and zero cloud API expenses are non-negotiable requirements for banking data pipelines.
  - *Decision*: Strictly prohibit generative AI / LLM APIs in the extraction and classification pipelines. Use an explainable deterministic rule engine + calibrated scikit-learn TF-IDF Logistic Regression.
  - *Consequence*: Zero data leakage, instant throughput, full explainability.

- **ADR-003: Page-Level PDF Type Detection**
  - *Context*: Bank statements frequently combine digital text pages with scanned attachments or image pages.
  - *Decision*: Inspect and classify every page independently (`DIGITAL`, `SCANNED`, `HYBRID`) based on font integrity, text density, and raster image area.
  - *Consequence*: OCR runs only on scanned or broken-font pages, eliminating redundant OCR slowdowns on native digital pages.

- **ADR-004: Raw Financial Value Preservation and Bounded Auto-Repair**
  - *Context*: OCR misreads and tabular continuation lines can create reconciliation errors.
  - *Decision*: Never silently fabricate or alter transaction amounts to force reconciliation. Preserve `raw_debit`, `raw_credit`, `raw_balance`, and record all repairs (`REPAIRED_DIRECTION`, `BALANCE_MISMATCH`).
  - *Consequence*: 100% auditability for accountants and credit analysts.

- **ADR-005: Formula Injection Defense in CSV and XLSX Exports**
  - *Context*: Malicious or corrupted narrations starting with `=`, `+`, `-`, or `@` can execute macros when opened in Microsoft Excel.
  - *Decision*: Prepend a single quote `'` to neutralize formula injection in both CSV and XLSX outputs.

- **ADR-006: Transactional Outbox Pattern with `FOR UPDATE SKIP LOCKED`**
  - *Context*: Publishing directly to a message broker inside an API request risks "phantom jobs" (broker succeeds while DB rolls back) or lost jobs (DB commits while broker publish fails).
  - *Decision*: Commit `JobModel`, `JobEventModel`, and `OutboxEventModel` inside a single PostgreSQL ACID transaction on `POST /v1/jobs`, and use an isolated `outbox-relay` worker polling via `SELECT ... FOR UPDATE SKIP LOCKED` to publish into Redis Streams.
  - *Consequence*: Zero phantom jobs and clean at-least-once handoff while keeping ingestion latency low.

- **ADR-007: Dual-Lane Redis Streams (`fast_digital` vs `heavy_ocr`) with Auto-Promotion**
  - *Context*: Running full `pdfplumber`/`pypdfium2` page inspection synchronously at intake violates sub-50 ms ingestion budgets, while running multi-page Tesseract OCR on the same queue as digital PDFs causes severe head-of-line blocking.
  - *Decision*: Route uploads at intake using an O(1) byte-sample heuristic (`lane_router.py`) into `jobs:fast_digital` or `jobs:heavy_ocr`. If a `fast_digital` worker discovers scanned/hybrid pages during `detect_document_type()`, it promotes the job to `jobs:heavy_ocr` via the outbox without incrementing retry attempts.
  - *Consequence*: Fast digital statements stay isolated from CPU-heavy OCR queues without slowing down gateway intake.

- **ADR-008: Worker Visibility Leases, Fencing Check & Crash Reaper**
  - *Context*: Long-running multi-page OCR containers can be terminated mid-job, leaving rows stuck in `EXTRACTING`.
  - *Decision*: Workers acquire a 30s DB lease renewed every 5s via background heartbeat and assert `lease_owner == worker_id` before committing `RECONCILED`. A separate `reaper` process reclaims expired leases and cleans orphaned Redis PEL entries via `XAUTOCLAIM`.
  - *Consequence*: Automatic recovery from worker crashes with fencing protection against stale zombie workers.

- **ADR-009: Transient Exponential Backoff vs. Immediate Permanent DLQ + Replay**
  - *Context*: Retrying permanent errors (corrupt `%PDF-` headers, bad decryption keys) wastes worker capacity, while transient storage/timeout blips benefit from bounded retries.
  - *Decision*: Classify `STORAGE_ERROR`, `OCR_TIMEOUT`, and transient IO faults for `2s → 8s → 32s` (+ jitter) backoff retries, while routing `NOT_A_PDF`, `PDF_CORRUPT`, `PDF_ENCRYPTED_BAD_KEY`, and `TOO_MANY_PAGES` straight to `DLQ` with RFC 7807 diagnostics and `POST /v1/jobs/{id}/replay` (supporting corrected password/webhook overrides).
  - *Consequence*: Fast failure visibility and safe operator recovery without manual DB intervention.

- **ADR-010: Stripe-Style Signed Webhooks, Delivery Ledger & Per-Endpoint Circuit Breakers**
  - *Context*: Slow or offline customer webhook receivers can stall delivery pipelines and expose receivers to spoofed or replayed payloads.
  - *Decision*: Sign raw JSON payloads using `X-Signature: t=<unix>,v1=<hmac_sha256>` with a 300s replay tolerance window, log every attempt in `webhook_deliveries`, and isolate failing endpoints using `CLOSED → OPEN → HALF_OPEN` circuit breakers keyed by normalized endpoint URL. Include an in-app Webhook Receiver Sandbox (`/v1/sandbox/*`) for live local verification.
  - *Consequence*: One unresponsive endpoint fast-defers during cooldown without delaying deliveries to healthy tenants.
