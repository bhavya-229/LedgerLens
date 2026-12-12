import { ApiError } from './api';
import type {
  AsyncJob,
  CircuitBreaker,
  JobAcceptedResponse,
  QueueMetrics,
  SandboxMode,
  SandboxState,
} from '../types';

const rawBase = (import.meta.env.VITE_API_URL as string | undefined) || '';
const V1_BASE = rawBase ? `${rawBase.replace(/\/$/, '')}/v1` : '/v1';

async function parseError(res: Response, fallback: string): Promise<ApiError> {
  const errorData = await res.json().catch(() => ({}));
  const code = errorData.detail?.code || errorData.code;
  const message = errorData.detail?.detail || errorData.detail?.message || errorData.detail || fallback;
  return new ApiError(typeof message === 'string' ? message : fallback, code, res.status, errorData);
}

export async function submitAsyncJob(
  file: File,
  opts?: {
    idempotencyKey?: string;
    webhookUrl?: string;
    password?: string;
    laneOverride?: string;
  }
): Promise<JobAcceptedResponse> {
  const formData = new FormData();
  formData.append('file', file);
  if (opts?.webhookUrl?.trim()) formData.append('webhook_url', opts.webhookUrl.trim());
  if (opts?.password) formData.append('password', opts.password);
  if (opts?.laneOverride) formData.append('lane_override', opts.laneOverride);

  const headers: Record<string, string> = {};
  if (opts?.idempotencyKey?.trim()) {
    headers['Idempotency-Key'] = opts.idempotencyKey.trim();
  }

  const res = await fetch(`${V1_BASE}/jobs`, {
    method: 'POST',
    headers,
    body: formData,
  });

  if (!res.ok) {
    throw await parseError(res, 'Failed to submit async job.');
  }
  return res.json();
}

export async function submitSampleAsyncJob(
  sampleKey: string,
  opts?: {
    idempotencyKey?: string;
    webhookUrl?: string;
    password?: string;
  }
): Promise<JobAcceptedResponse> {
  const formData = new FormData();
  if (opts?.webhookUrl?.trim()) formData.append('webhook_url', opts.webhookUrl.trim());
  if (opts?.password) formData.append('password', opts.password);

  const headers: Record<string, string> = {};
  if (opts?.idempotencyKey?.trim()) {
    headers['Idempotency-Key'] = opts.idempotencyKey.trim();
  }

  const res = await fetch(`${V1_BASE}/jobs/samples/${encodeURIComponent(sampleKey)}`, {
    method: 'POST',
    headers,
    body: formData,
  });

  if (!res.ok) {
    throw await parseError(res, 'Failed to launch sample async job.');
  }
  return res.json();
}

export async function listAsyncJobs(statusFilter?: string): Promise<AsyncJob[]> {
  const url = statusFilter
    ? `${V1_BASE}/jobs?status=${encodeURIComponent(statusFilter)}`
    : `${V1_BASE}/jobs`;
  const res = await fetch(url);
  if (!res.ok) {
    throw await parseError(res, 'Failed to fetch async jobs.');
  }
  return res.json();
}

export async function getAsyncJob(jobId: string): Promise<AsyncJob> {
  const res = await fetch(`${V1_BASE}/jobs/${encodeURIComponent(jobId)}`);
  if (!res.ok) {
    throw await parseError(res, 'Failed to load job details.');
  }
  return res.json();
}

export async function replayAsyncJob(
  jobId: string,
  payload?: { password?: string; webhook_url?: string }
): Promise<AsyncJob> {
  const res = await fetch(`${V1_BASE}/jobs/${encodeURIComponent(jobId)}/replay`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {}),
  });
  if (!res.ok) {
    throw await parseError(res, 'Failed to replay job.');
  }
  return res.json();
}

export async function retryJobWebhook(jobId: string): Promise<AsyncJob> {
  const res = await fetch(`${V1_BASE}/jobs/${encodeURIComponent(jobId)}/webhook/retry`, {
    method: 'POST',
  });
  if (!res.ok) {
    throw await parseError(res, 'Failed to retry webhook delivery.');
  }
  return res.json();
}

export async function getQueueMetrics(): Promise<QueueMetrics> {
  const res = await fetch(`${V1_BASE}/jobs/metrics`);
  if (!res.ok) {
    throw await parseError(res, 'Failed to fetch queue metrics.');
  }
  return res.json();
}

export async function listCircuitBreakers(): Promise<CircuitBreaker[]> {
  const res = await fetch(`${V1_BASE}/webhooks/circuit-breakers`);
  if (!res.ok) {
    throw await parseError(res, 'Failed to load circuit breakers.');
  }
  return res.json();
}

export async function resetCircuitBreakers(endpointKey?: string): Promise<void> {
  const url = endpointKey
    ? `${V1_BASE}/webhooks/circuit-breakers/reset?endpoint_key=${encodeURIComponent(endpointKey)}`
    : `${V1_BASE}/webhooks/circuit-breakers/reset`;
  const res = await fetch(url, { method: 'POST' });
  if (!res.ok) {
    throw await parseError(res, 'Failed to reset circuit breakers.');
  }
}

export async function getSandboxState(): Promise<SandboxState> {
  const res = await fetch(`${V1_BASE}/sandbox/state`);
  if (!res.ok) {
    throw await parseError(res, 'Failed to load sandbox state.');
  }
  return res.json();
}

export async function updateSandboxMode(
  mode: SandboxMode,
  signingSecret?: string,
  delayMs?: number
): Promise<SandboxState> {
  const res = await fetch(`${V1_BASE}/sandbox/mode`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      mode,
      signing_secret: signingSecret,
      delay_ms: delayMs,
    }),
  });
  if (!res.ok) {
    throw await parseError(res, 'Failed to update sandbox mode.');
  }
  return res.json();
}

export async function verifySandboxPayload(payload: {
  raw_body: string;
  signature_header?: string | null;
  signing_secret?: string;
}): Promise<{ hmac_status: string; reason: string }> {
  const res = await fetch(`${V1_BASE}/sandbox/verify`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!res.ok) {
    throw await parseError(res, 'Failed to verify signature.');
  }
  return res.json();
}

export async function clearSandboxEvents(): Promise<void> {
  const res = await fetch(`${V1_BASE}/sandbox/events`, { method: 'DELETE' });
  if (!res.ok) {
    throw await parseError(res, 'Failed to clear sandbox events.');
  }
}

export function getJobsSseUrl(): string {
  return `${V1_BASE}/jobs/events`;
}

export function getJobSseUrl(jobId: string): string {
  return `${V1_BASE}/jobs/${encodeURIComponent(jobId)}/events`;
}

export function getSandboxSseUrl(): string {
  return `${V1_BASE}/sandbox/events`;
}
