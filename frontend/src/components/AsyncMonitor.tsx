import React, { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  KeyRound,
  Layers,
  Play,
  Radio,
  RefreshCw,
  Send,
  ShieldAlert,
  UploadCloud,
  Zap,
} from 'lucide-react';
import {
  getAsyncJob,
  getJobsSseUrl,
  getQueueMetrics,
  getSandboxSseUrl,
  getSandboxState,
  listAsyncJobs,
  listCircuitBreakers,
  replayAsyncJob,
  retryJobWebhook,
  submitAsyncJob,
  submitSampleAsyncJob,
} from '../lib/asyncApi';
import { getStatement } from '../lib/api';
import { JobStepper } from './JobStepper';
import { WebhookSandboxPanel } from './WebhookSandboxPanel';
import type {
  AsyncJob,
  CircuitBreaker,
  QueueMetrics,
  SandboxState,
  StatementRecord,
} from '../types';

interface AsyncMonitorProps {
  onOpenStatement: (record: StatementRecord) => void;
}

export const AsyncMonitor: React.FC<AsyncMonitorProps> = ({ onOpenStatement }) => {
  const [jobs, setJobs] = useState<AsyncJob[]>([]);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [metrics, setMetrics] = useState<QueueMetrics | null>(null);
  const [sandboxState, setSandboxState] = useState<SandboxState | null>(null);
  const [circuitBreakers, setCircuitBreakers] = useState<CircuitBreaker[]>([]);
  const [sseConnected, setSseConnected] = useState(false);

  // Submission form state
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [idempotencyKey, setIdempotencyKey] = useState<string>(() => crypto.randomUUID());
  const [webhookUrl, setWebhookUrl] = useState<string>('');
  const [pdfPassword, setPdfPassword] = useState<string>('');
  const [lastIngestMs, setLastIngestMs] = useState<number | null>(null);
  const [lastReplayFlag, setLastReplayFlag] = useState<boolean>(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  const selectedJob = jobs.find((j) => j.id === selectedJobId) || jobs[0] || null;

  const refreshAll = useCallback(async () => {
    const [jobList, qMetrics, sbState, breakers] = await Promise.all([
      listAsyncJobs(),
      getQueueMetrics(),
      getSandboxState(),
      listCircuitBreakers(),
    ]);
    setJobs(jobList);
    setMetrics(qMetrics);
    setSandboxState(sbState);
    setCircuitBreakers(breakers);
    if (sbState.internal_webhook_url && !webhookUrl) {
      setWebhookUrl(sbState.internal_webhook_url);
    }
  }, [webhookUrl]);

  useEffect(() => {
    let cancelled = false;
    Promise.all([listAsyncJobs(), getQueueMetrics(), getSandboxState(), listCircuitBreakers()])
      .then(([jobList, qMetrics, sbState, breakers]) => {
        if (cancelled) return;
        setJobs(jobList);
        setMetrics(qMetrics);
        setSandboxState(sbState);
        setCircuitBreakers(breakers);
        if (sbState.internal_webhook_url) {
          setWebhookUrl((prev) => prev || sbState.internal_webhook_url);
        }
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  // Global Jobs SSE Stream
  useEffect(() => {
    const es = new EventSource(getJobsSseUrl());
    es.onopen = () => setSseConnected(true);
    es.onerror = () => setSseConnected(false);

    es.addEventListener('snapshot', (e: MessageEvent) => {
      try {
        const parsed = JSON.parse(e.data);
        if (Array.isArray(parsed.jobs)) {
          setJobs(parsed.jobs);
        }
      } catch {
        // Ignore malformed snapshot
      }
    });

    es.addEventListener('job_update', (e: MessageEvent) => {
      try {
        const parsed = JSON.parse(e.data);
        const updated: AsyncJob | undefined = parsed.job;
        if (!updated) return;
        setJobs((prev) => {
          const exists = prev.some((j) => j.id === updated.id);
          if (exists) {
            return prev.map((j) => (j.id === updated.id ? updated : j));
          }
          return [updated, ...prev];
        });
        getQueueMetrics().then(setMetrics).catch(() => undefined);
        listCircuitBreakers().then(setCircuitBreakers).catch(() => undefined);
      } catch {
        // Ignore malformed update
      }
    });

    return () => {
      es.close();
      setSseConnected(false);
    };
  }, []);

  // Sandbox SSE Stream
  useEffect(() => {
    const es = new EventSource(getSandboxSseUrl());
    es.addEventListener('sandbox_webhook', () => {
      getSandboxState().then(setSandboxState).catch(() => undefined);
      listCircuitBreakers().then(setCircuitBreakers).catch(() => undefined);
    });
    return () => es.close();
  }, []);

  const handleUploadSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedFile) {
      setSubmitError('Please choose a PDF file or use a quick demo trigger below.');
      return;
    }
    setSubmitting(true);
    setSubmitError(null);
    try {
      const ack = await submitAsyncJob(selectedFile, {
        idempotencyKey,
        webhookUrl,
        password: pdfPassword || undefined,
      });
      setLastIngestMs(ack.ingest_latency_ms);
      setLastReplayFlag(ack.idempotent_replay);
      setSelectedJobId(ack.job_id);
      const detail = await getAsyncJob(ack.job_id);
      setJobs((prev) => {
        const filtered = prev.filter((j) => j.id !== detail.id);
        return [detail, ...filtered];
      });
    } catch (err: unknown) {
      setSubmitError(err instanceof Error ? err.message : 'Submission failed.');
    } finally {
      setSubmitting(false);
    }
  };

  const handleSampleLaunch = async (sampleKey: string) => {
    setSubmitting(true);
    setSubmitError(null);
    const freshKey = crypto.randomUUID();
    setIdempotencyKey(freshKey);
    try {
      const ack = await submitSampleAsyncJob(sampleKey, {
        idempotencyKey: freshKey,
        webhookUrl,
      });
      setLastIngestMs(ack.ingest_latency_ms);
      setLastReplayFlag(ack.idempotent_replay);
      setSelectedJobId(ack.job_id);
      const detail = await getAsyncJob(ack.job_id);
      setJobs((prev) => [detail, ...prev.filter((j) => j.id !== detail.id)]);
    } catch (err: unknown) {
      setSubmitError(err instanceof Error ? err.message : 'Failed to launch sample job.');
    } finally {
      setSubmitting(false);
    }
  };

  const handleReplay = async (jobId: string, password?: string) => {
    const updated = await replayAsyncJob(jobId, { password });
    setJobs((prev) => prev.map((j) => (j.id === updated.id ? updated : j)));
  };

  const handleRetryWebhook = async (jobId: string) => {
    const updated = await retryJobWebhook(jobId);
    setJobs((prev) => prev.map((j) => (j.id === updated.id ? updated : j)));
  };

  const handleOpenStatement = async (statementId: string) => {
    const rec = await getStatement(statementId);
    onOpenStatement(rec);
  };

  return (
    <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-6 space-y-6">
      {/* Top Status & Queue Telemetry Bar */}
      <div className="bg-white border border-[#E4E2EC] rounded-2xl p-4 shadow-xs flex flex-wrap items-center justify-between gap-4">
        <div className="flex items-center gap-3">
          <div className="w-10 h-10 rounded-xl bg-indigo-50 border border-indigo-200 flex items-center justify-center text-[#2E2C8F]">
            <Layers className="w-5 h-5" />
          </div>
          <div>
            <h2 className="text-base font-extrabold text-[#1B1637]">
              Distributed Ingestion & Webhook Monitor
            </h2>
            <p className="text-xs text-[#5B5875]">
              FastAPI 202 Gateway • MinIO S3 • Postgres Transactional Outbox • Dual-Lane Redis Streams • HMAC Webhooks
            </p>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span
            className={`inline-flex items-center gap-1.5 font-bold px-3 py-1 rounded-full border ${
              sseConnected
                ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                : 'bg-amber-50 text-amber-700 border-amber-200'
            }`}
          >
            <Radio className={`w-3.5 h-3.5 ${sseConnected ? 'animate-pulse' : ''}`} />
            <span>{sseConnected ? 'SSE Live' : 'SSE Reconnecting'}</span>
          </span>
          <span className="font-mono bg-[#FAF7F0] border border-[#E4E2EC] px-2.5 py-1 rounded-lg">
            fast_digital: {metrics?.streams.fast_digital ?? 0}
          </span>
          <span className="font-mono bg-[#FAF7F0] border border-[#E4E2EC] px-2.5 py-1 rounded-lg">
            heavy_ocr: {metrics?.streams.heavy_ocr ?? 0}
          </span>
          <span className="font-mono bg-[#FAF7F0] border border-[#E4E2EC] px-2.5 py-1 rounded-lg">
            DLQ: {metrics?.status_counts?.DLQ ?? 0}
          </span>
          <button
            type="button"
            onClick={() => refreshAll()}
            className="p-1.5 rounded-lg border border-[#E4E2EC] hover:bg-slate-50 text-[#5B5875]"
            title="Refresh"
          >
            <RefreshCw className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* Submission Card + Quick Demo Triggers */}
      <form
        onSubmit={handleUploadSubmit}
        className="bg-white border border-[#E4E2EC] rounded-2xl p-5 shadow-xs space-y-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-extrabold text-[#1B1637]">
            Submit Statement to Async Gateway (POST /v1/jobs)
          </h3>
          {lastIngestMs != null && (
            <span className="inline-flex items-center gap-1.5 text-xs font-bold px-3 py-1 rounded-full bg-emerald-50 text-emerald-700 border border-emerald-200">
              <Zap className="w-3.5 h-3.5" />
              <span>
                202 Accepted in {lastIngestMs.toFixed(1)} ms
                {lastReplayFlag ? ' (Idempotent Replay)' : ''}
              </span>
            </span>
          )}
        </div>

        <div className="grid grid-cols-1 md:grid-cols-4 gap-3">
          <div>
            <label className="block text-[11px] font-bold text-[#5B5875] mb-1">PDF File</label>
            <input
              ref={fileRef}
              type="file"
              accept="application/pdf,.pdf"
              onChange={(e) => setSelectedFile(e.target.files?.[0] || null)}
              className="hidden"
            />
            <button
              type="button"
              onClick={() => fileRef.current?.click()}
              className="w-full flex items-center justify-center gap-2 text-xs font-semibold px-3 py-2 rounded-xl border border-dashed border-[#2E2C8F]/40 bg-[#FAF7F0] text-[#1B1637] hover:bg-indigo-50/50 transition truncate"
            >
              <UploadCloud className="w-4 h-4 text-[#2E2C8F] shrink-0" />
              <span className="truncate">{selectedFile ? selectedFile.name : 'Choose PDF…'}</span>
            </button>
          </div>

          <div>
            <label className="block text-[11px] font-bold text-[#5B5875] mb-1">
              Idempotency-Key Header
            </label>
            <div className="flex gap-1.5">
              <input
                type="text"
                value={idempotencyKey}
                onChange={(e) => setIdempotencyKey(e.target.value)}
                className="w-full text-xs font-mono px-2.5 py-2 rounded-xl border border-[#E4E2EC] focus:outline-none focus:ring-2 focus:ring-indigo-200"
              />
              <button
                type="button"
                onClick={() => setIdempotencyKey(crypto.randomUUID())}
                className="px-2.5 py-2 rounded-xl border border-[#E4E2EC] text-xs font-bold text-[#5B5875] hover:bg-slate-50"
                title="Generate new Idempotency-Key"
              >
                <KeyRound className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          <div>
            <label className="block text-[11px] font-bold text-[#5B5875] mb-1">
              Webhook Target URL
            </label>
            <input
              type="url"
              value={webhookUrl}
              onChange={(e) => setWebhookUrl(e.target.value)}
              placeholder="http://api:8000/v1/sandbox/webhook"
              className="w-full text-xs font-mono px-2.5 py-2 rounded-xl border border-[#E4E2EC] focus:outline-none focus:ring-2 focus:ring-indigo-200"
            />
          </div>

          <div className="flex items-end gap-2">
            <div className="flex-1">
              <label className="block text-[11px] font-bold text-[#5B5875] mb-1">
                PDF Password (Opt)
              </label>
              <input
                type="password"
                value={pdfPassword}
                onChange={(e) => setPdfPassword(e.target.value)}
                placeholder="Optional"
                className="w-full text-xs px-2.5 py-2 rounded-xl border border-[#E4E2EC] focus:outline-none focus:ring-2 focus:ring-indigo-200"
              />
            </div>
            <button
              type="submit"
              disabled={submitting}
              className="inline-flex items-center gap-1.5 text-xs font-bold bg-[#2E2C8F] hover:bg-[#24124F] disabled:opacity-60 text-white px-4 py-2 rounded-xl transition shadow-xs"
            >
              <Send className="w-3.5 h-3.5" />
              <span>Enqueue</span>
            </button>
          </div>
        </div>

        {/* Built-in Demo Scenarios */}
        <div className="flex flex-wrap items-center gap-2 pt-2 border-t border-[#E4E2EC]">
          <span className="text-[11px] font-bold text-[#5B5875] mr-1">Quick Demo Scenarios:</span>
          <button
            type="button"
            disabled={submitting}
            onClick={() => handleSampleLaunch('cba')}
            className="inline-flex items-center gap-1 text-[11px] font-bold px-2.5 py-1.5 rounded-lg bg-indigo-50 text-[#2E2C8F] border border-indigo-200 hover:bg-indigo-100"
          >
            <Play className="w-3 h-3" />
            <span>CommBank Digital (fast_digital)</span>
          </button>
          <button
            type="button"
            disabled={submitting}
            onClick={() => handleSampleLaunch('au100')}
            className="inline-flex items-center gap-1 text-[11px] font-bold px-2.5 py-1.5 rounded-lg bg-amber-50 text-amber-800 border border-amber-200 hover:bg-amber-100"
          >
            <Play className="w-3 h-3" />
            <span>AU 100 Scanned OCR (heavy_ocr)</span>
          </button>
          <button
            type="button"
            disabled={submitting}
            onClick={() => handleSampleLaunch('bad_key')}
            className="inline-flex items-center gap-1 text-[11px] font-bold px-2.5 py-1.5 rounded-lg bg-rose-50 text-rose-700 border border-rose-200 hover:bg-rose-100"
          >
            <ShieldAlert className="w-3 h-3" />
            <span>Encrypted Bad Key (→ DLQ)</span>
          </button>
          <button
            type="button"
            disabled={submitting}
            onClick={() => handleSampleLaunch('corrupt_header')}
            className="inline-flex items-center gap-1 text-[11px] font-bold px-2.5 py-1.5 rounded-lg bg-rose-50 text-rose-700 border border-rose-200 hover:bg-rose-100"
          >
            <AlertTriangle className="w-3 h-3" />
            <span>Corrupt %PDF- Header (→ DLQ)</span>
          </button>
        </div>

        {submitError && (
          <div className="text-xs text-rose-700 bg-rose-50 border border-rose-200 rounded-xl px-3 py-2">
            {submitError}
          </div>
        )}
      </form>

      {/* Main Split: Job List + Active Job Stepper */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
        <div className="lg:col-span-4 bg-white border border-[#E4E2EC] rounded-2xl p-4 shadow-xs space-y-3">
          <div className="flex items-center justify-between">
            <h3 className="text-sm font-extrabold text-[#1B1637]">Recent Jobs ({jobs.length})</h3>
            <span className="text-[11px] text-[#5B5875]">Click to inspect</span>
          </div>

          <div className="space-y-2 max-h-[540px] overflow-y-auto pr-1">
            {jobs.length === 0 ? (
              <div className="text-xs text-[#5B5875] bg-slate-50 border border-[#E4E2EC] rounded-xl p-6 text-center">
                No async jobs queued yet. Enqueue a PDF or trigger a demo scenario above.
              </div>
            ) : (
              jobs.map((j) => {
                const isSelected = selectedJob?.id === j.id;
                return (
                  <button
                    key={j.id}
                    type="button"
                    onClick={() => setSelectedJobId(j.id)}
                    className={`w-full text-left p-3 rounded-xl border transition ${
                      isSelected
                        ? 'bg-indigo-50/70 border-[#2E2C8F] shadow-2xs'
                        : 'bg-slate-50/40 border-[#E4E2EC] hover:bg-slate-50'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="text-xs font-bold text-[#1B1637] truncate">{j.filename}</span>
                      <span
                        className={`text-[10px] font-extrabold px-2 py-0.5 rounded-full shrink-0 ${
                          j.status === 'WEBHOOK_DELIVERED' || j.status === 'RECONCILED'
                            ? 'bg-emerald-100 text-emerald-800'
                            : j.status === 'DLQ' || j.status === 'WEBHOOK_FAILED'
                            ? 'bg-rose-100 text-rose-800'
                            : j.status === 'RETRY_SCHEDULED'
                            ? 'bg-amber-100 text-amber-800'
                            : 'bg-blue-100 text-blue-800'
                        }`}
                      >
                        {j.status}
                      </span>
                    </div>
                    <div className="flex items-center justify-between text-[11px] text-[#5B5875] mt-1 font-mono">
                      <span>{j.lane}</span>
                      <span>
                        {j.ingest_latency_ms != null ? `${j.ingest_latency_ms.toFixed(1)}ms` : ''}
                      </span>
                    </div>
                  </button>
                );
              })
            )}
          </div>
        </div>

        <div className="lg:col-span-8 space-y-6">
          {selectedJob ? (
            <JobStepper
              job={selectedJob}
              onReplay={handleReplay}
              onOpenStatement={handleOpenStatement}
              onRetryWebhook={handleRetryWebhook}
            />
          ) : (
            <div className="bg-white border border-[#E4E2EC] rounded-2xl p-10 text-center text-sm text-[#5B5875]">
              Select a job on the left to inspect its live state stepper and event log.
            </div>
          )}

          <WebhookSandboxPanel
            sandboxState={sandboxState}
            circuitBreakers={circuitBreakers}
            deliveries={selectedJob?.deliveries || []}
            onRefresh={refreshAll}
          />
        </div>
      </div>
    </div>
  );
};
