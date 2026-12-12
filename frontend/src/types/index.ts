export type PageType = 'DIGITAL' | 'SCANNED' | 'HYBRID';
export type DocType = 'DIGITAL' | 'SCANNED' | 'MIXED';
export type ClassificationSource = 'RULE' | 'ML' | 'MANUAL' | 'UNCLASSIFIED';

export interface PageTypeMetrics {
  page_number: number;
  page_type: PageType;
  meaningful_text_count: number;
  total_char_count: number;
  garbage_char_ratio: number;
  image_count: number;
  image_area_ratio: number;
  width: number;
  height: number;
  reason: string;
}

export interface DocumentTypeReport {
  doc_type: DocType;
  total_pages: number;
  digital_page_count: number;
  scanned_page_count: number;
  hybrid_page_count: number;
  pages: PageTypeMetrics[];
  reason: string;
}

export interface NormalizedTransaction {
  id: string;
  statement_id?: string;
  line_number: number;
  page_number: number;
  date: string | null;
  date_raw: string;
  value_date?: string | null;
  description: string;
  description_raw: string;
  ref_no?: string | null;
  channel?: string | null;
  counterparty?: string | null;
  debit: string | null;
  credit: string | null;
  amount: string | null;
  balance: string | null;
  currency: string;
  raw_debit?: string | null;
  raw_credit?: string | null;
  raw_balance?: string | null;
  category: string;
  subcategory?: string | null;
  category_source: ClassificationSource;
  category_confidence: number;
  rule_id?: string | null;
  ml_top3?: Array<{ category: string; probability: number }>;
  user_edited: boolean;
  flags: string[];
  row_confidence: number;
}

export interface ReconciliationSummary {
  total_transactions: number;
  reconciled_count: number;
  mismatch_count: number;
  quality_score: number;
  total_debits: string;
  total_credits: string;
  net_movement: string;
  opening_balance?: string | null;
  closing_balance?: string | null;
  statement_reconciled: boolean;
  discrepancy_explanation: string;
}

export interface StatementMetadata {
  bank_name?: string;
  account_name?: string;
  account_number?: string;
  account_identifier_type?: string;
  sort_code_or_bsb?: string;
  statement_period_start?: string;
  statement_period_end?: string;
  currency?: string;
  opening_balance?: string;
  closing_balance?: string;
}

export interface StatementRecord {
  id: string;
  filename: string;
  sha256: string;
  file_size_bytes: number;
  page_count: number;
  doc_type_report: DocumentTypeReport;
  reconciliation_summary: ReconciliationSummary;
  transactions: NormalizedTransaction[];
  metadata?: StatementMetadata;
  created_at: string;
}

export interface StatementSummary {
  id: string;
  filename: string;
  file_size_bytes: number;
  page_count: number;
  created_at: string;
  currency: string;
  transaction_count: number;
  quality_score: number;
  statement_reconciled: boolean;
  bank_name?: string | null;
}

export type AsyncJobStatus =
  | 'QUEUED'
  | 'STORED'
  | 'EXTRACTING'
  | 'RECONCILED'
  | 'WEBHOOK_DELIVERED'
  | 'RETRY_SCHEDULED'
  | 'DLQ'
  | 'WEBHOOK_FAILED';

export type QueueLane = 'fast_digital' | 'heavy_ocr';

export interface JobEvent {
  id: number;
  job_id: string;
  status: string;
  lane?: string | null;
  worker_id?: string | null;
  attempt: number;
  message: string;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface WebhookDelivery {
  id: string;
  job_id: string;
  endpoint_key: string;
  webhook_url: string;
  attempt_number: number;
  status: string;
  http_status?: number | null;
  latency_ms?: number | null;
  signature_header?: string | null;
  response_excerpt?: string | null;
  error_message?: string | null;
  next_retry_at?: string | null;
  created_at: string;
}

export interface CircuitBreaker {
  endpoint_key: string;
  state: 'CLOSED' | 'OPEN' | 'HALF_OPEN';
  consecutive_failures: number;
  total_failures: number;
  total_successes: number;
  last_failure_at?: string | null;
  opened_at?: string | null;
  cooldown_until?: string | null;
  last_error?: string | null;
  updated_at: string;
}

export interface AsyncJob {
  id: string;
  idempotency_key?: string | null;
  filename: string;
  sha256: string;
  file_size_bytes: number;
  object_key: string;
  lane: QueueLane | string;
  status: AsyncJobStatus | string;
  stage_detail?: string | null;
  webhook_url?: string | null;
  statement_id?: string | null;
  attempt_count: number;
  max_attempts: number;
  next_retry_at?: string | null;
  lease_owner?: string | null;
  lease_expires_at?: string | null;
  heartbeat_at?: string | null;
  error_code?: string | null;
  error_problem?: Record<string, unknown> | null;
  failure_kind?: string | null;
  webhook_status?: string | null;
  webhook_attempt_count: number;
  webhook_next_retry_at?: string | null;
  ingest_latency_ms?: number | null;
  processing_latency_ms?: number | null;
  created_at: string;
  updated_at: string;
  completed_at?: string | null;
  events: JobEvent[];
  deliveries: WebhookDelivery[];
}

export interface JobAcceptedResponse {
  job_id: string;
  status: string;
  lane: string;
  sha256: string;
  file_size_bytes: number;
  idempotency_key?: string | null;
  idempotent_replay: boolean;
  ingest_latency_ms: number;
  links: Record<string, string>;
}

export interface QueueMetrics {
  streams: {
    fast_digital: number;
    heavy_ocr: number;
    webhooks: number;
  };
  status_counts: Record<string, number>;
  total_jobs: number;
}

export type SandboxMode = 'healthy_200' | 'fail_500' | 'timeout' | 'tamper_verify';

export interface SandboxWebhookEvent {
  id: string;
  job_id?: string | null;
  headers: Record<string, string>;
  raw_body: string;
  parsed_json?: Record<string, unknown> | null;
  signature_header?: string | null;
  hmac_status: 'VALID' | 'TAMPERED' | 'REPLAY_EXPIRED' | 'MISSING' | string;
  hmac_reason: string;
  simulated_http_status: number;
  received_at: string;
}

export interface SandboxState {
  mode: SandboxMode;
  signing_secret: string;
  delay_ms: number;
  internal_webhook_url: string;
  events: SandboxWebhookEvent[];
}
