import React, { useState } from 'react';
import {
  CheckCircle2,
  Clock,
  Cpu,
  Database,
  ExternalLink,
  RefreshCw,
  Send,
  ShieldAlert,
  XCircle,
} from 'lucide-react';
import type { AsyncJob } from '../types';

interface JobStepperProps {
  job: AsyncJob;
  onReplay: (jobId: string, password?: string) => Promise<void>;
  onOpenStatement?: (statementId: string) => void;
  onRetryWebhook?: (jobId: string) => Promise<void>;
}

const STEPS = [
  { key: 'QUEUED', label: 'QUEUED', sub: 'Gateway 202' },
  { key: 'STORED', label: 'STORED', sub: 'MinIO + Outbox' },
  { key: 'EXTRACTING', label: 'EXTRACTING', sub: 'Leased Worker' },
  { key: 'RECONCILED', label: 'RECONCILED', sub: 'Decimal + ML' },
  { key: 'WEBHOOK_DELIVERED', label: 'WEBHOOK_DELIVERED', sub: 'HMAC Signed' },
] as const;

const STEP_RANK: Record<string, number> = {
  QUEUED: 0,
  STORED: 1,
  EXTRACTING: 2,
  RETRY_SCHEDULED: 2,
  RECONCILED: 3,
  WEBHOOK_FAILED: 4,
  WEBHOOK_DELIVERED: 4,
};

function getReachedRank(job: AsyncJob): number {
  if (job.status === 'DLQ') {
    if (job.events.some((e) => e.status === 'EXTRACTING')) return 2;
    if (job.events.some((e) => e.status === 'STORED')) return 1;
    return 0;
  }
  return STEP_RANK[job.status] ?? 0;
}

export const JobStepper: React.FC<JobStepperProps> = ({
  job,
  onReplay,
  onOpenStatement,
  onRetryWebhook,
}) => {
  const [replayPassword, setReplayPassword] = useState('');
  const [replaying, setReplaying] = useState(false);

  const reachedRank = getReachedRank(job);
  const isDlq = job.status === 'DLQ';
  const isRetrying = job.status === 'RETRY_SCHEDULED';
  const isWebhookFailed = job.status === 'WEBHOOK_FAILED';
  const needsKeyHint =
    job.error_code === 'PDF_ENCRYPTED_BAD_KEY' ||
    job.error_code === 'PDF_ENCRYPTED' ||
    job.error_code === 'WRONG_PASSWORD';

  const handleReplayClick = async () => {
    setReplaying(true);
    try {
      await onReplay(job.id, replayPassword.trim() || undefined);
      setReplayPassword('');
    } finally {
      setReplaying(false);
    }
  };

  return (
    <div className="bg-white border border-[#E4E2EC] rounded-2xl p-5 shadow-xs space-y-5">
      {/* Header Metadata Row */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-base font-extrabold text-[#1B1637]">{job.filename}</h3>
            <span
              className={`text-[11px] font-bold px-2.5 py-0.5 rounded-full border ${
                job.lane === 'heavy_ocr'
                  ? 'bg-amber-50 text-amber-800 border-amber-200'
                  : 'bg-indigo-50 text-[#2E2C8F] border-indigo-200'
              }`}
            >
              {job.lane}
            </span>
            <span
              className={`text-[11px] font-bold px-2.5 py-0.5 rounded-full border ${
                job.status === 'WEBHOOK_DELIVERED' || job.status === 'RECONCILED'
                  ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                  : isDlq || isWebhookFailed
                  ? 'bg-rose-50 text-rose-700 border-rose-200'
                  : isRetrying
                  ? 'bg-amber-50 text-amber-700 border-amber-200'
                  : 'bg-blue-50 text-blue-700 border-blue-200'
              }`}
            >
              {job.status}
            </span>
          </div>
          <p className="text-xs text-[#5B5875] mt-1 font-mono">
            job={job.id} • sha256={job.sha256.slice(0, 16)}… • {(job.file_size_bytes / 1024).toFixed(1)} KB
            {job.ingest_latency_ms != null && ` • ingest=${job.ingest_latency_ms}ms`}
            {job.processing_latency_ms != null && ` • proc=${job.processing_latency_ms}ms`}
          </p>
        </div>

        <div className="flex items-center gap-2">
          {job.statement_id && onOpenStatement && (
            <button
              type="button"
              onClick={() => onOpenStatement(job.statement_id!)}
              className="inline-flex items-center space-x-1.5 text-xs font-bold bg-[#2E2C8F] text-white px-3.5 py-2 rounded-xl hover:bg-[#24124F] transition shadow-xs"
            >
              <span>Open Statement Workspace</span>
              <ExternalLink className="w-3.5 h-3.5" />
            </button>
          )}
          {isWebhookFailed && onRetryWebhook && (
            <button
              type="button"
              onClick={() => onRetryWebhook(job.id)}
              className="inline-flex items-center space-x-1.5 text-xs font-bold bg-amber-600 text-white px-3 py-2 rounded-xl hover:bg-amber-700 transition"
            >
              <Send className="w-3.5 h-3.5" />
              <span>Retry Webhook</span>
            </button>
          )}
        </div>
      </div>

      {/* 5-Step Pipeline Stepper */}
      <div className="grid grid-cols-1 sm:grid-cols-5 gap-2.5">
        {STEPS.map((step, idx) => {
          const noWebhookEnd = step.key === 'WEBHOOK_DELIVERED' && !job.webhook_url;
          const isCompleted =
            !noWebhookEnd &&
            (reachedRank > idx ||
              (reachedRank === idx &&
                ((idx === 3 && job.status === 'RECONCILED') ||
                  (idx === 4 && job.status === 'WEBHOOK_DELIVERED'))));
          const isActive =
            !noWebhookEnd &&
            !isDlq &&
            !isCompleted &&
            reachedRank === idx;
          const isFailedHere = (isDlq && reachedRank === idx) || (isWebhookFailed && idx === 4);

          return (
            <div
              key={step.key}
              className={`rounded-xl border p-3 transition ${
                isFailedHere
                  ? 'bg-rose-50/90 border-rose-300'
                  : isCompleted
                  ? 'bg-emerald-50/80 border-emerald-200'
                  : isActive
                  ? 'bg-indigo-50/80 border-[#4040D6] ring-2 ring-indigo-200/70'
                  : 'bg-slate-50/70 border-[#E4E2EC] opacity-65'
              }`}
            >
              <div className="flex items-center justify-between mb-1">
                <span className="text-[10px] font-bold tracking-wide text-[#5B5875]">
                  STEP {idx + 1}
                </span>
                {isFailedHere ? (
                  <XCircle className="w-4 h-4 text-rose-600" />
                ) : isCompleted ? (
                  <CheckCircle2 className="w-4 h-4 text-emerald-600" />
                ) : isActive ? (
                  <Clock className="w-4 h-4 text-[#2E2C8F] animate-pulse" />
                ) : (
                  <Database className="w-3.5 h-3.5 text-slate-400" />
                )}
              </div>
              <div className="text-[11px] font-extrabold text-[#1B1637] truncate">{step.label}</div>
              <div className="text-[10px] text-[#5B5875] mt-0.5">
                {noWebhookEnd ? 'No webhook_url' : step.sub}
              </div>
            </div>
          );
        })}
      </div>

      {/* Lease / Heartbeat & Attempt Bar */}
      <div className="flex flex-wrap items-center gap-4 text-xs bg-[#FAF7F0] border border-[#E4E2EC] rounded-xl px-4 py-2.5 text-[#5B5875]">
        <span className="inline-flex items-center gap-1.5">
          <Cpu className="w-3.5 h-3.5 text-[#2E2C8F]" />
          <strong className="text-[#1B1637]">Attempts:</strong> {job.attempt_count}/{job.max_attempts}
        </span>
        {job.lease_owner && (
          <span>
            <strong className="text-[#1B1637]">Lease Owner:</strong>{' '}
            <code className="font-mono text-[#2E2C8F]">{job.lease_owner}</code>
          </span>
        )}
        {job.heartbeat_at && (
          <span>
            <strong className="text-[#1B1637]">Last Heartbeat:</strong>{' '}
            {new Date(job.heartbeat_at).toLocaleTimeString()}
          </span>
        )}
        {job.stage_detail && (
          <span className="ml-auto font-medium text-[#1B1637]">{job.stage_detail}</span>
        )}
      </div>

      {/* DLQ RFC 7807 Diagnostics + 1-Click Replay */}
      {isDlq && (
        <div className="bg-rose-50/70 border border-rose-200 rounded-xl p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex items-center gap-2 text-rose-800">
              <ShieldAlert className="w-5 h-5 text-rose-600" />
              <div>
                <div className="text-sm font-extrabold">
                  Dead-Letter Queue — {job.error_code || 'PROCESSING_FAILED'}
                </div>
                <div className="text-xs text-rose-700">
                  Failure Kind: <strong>{job.failure_kind || 'PERMANENT'}</strong> (RFC 7807 Problem Details)
                </div>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-2">
              {needsKeyHint && (
                <input
                  type="text"
                  value={replayPassword}
                  onChange={(e) => setReplayPassword(e.target.value)}
                  placeholder="Optional PDF password (e.g. befree2026)"
                  className="text-xs px-3 py-2 rounded-lg border border-rose-300 bg-white text-[#1B1637] w-60 focus:outline-none focus:ring-2 focus:ring-rose-300"
                />
              )}
              <button
                type="button"
                disabled={replaying}
                onClick={handleReplayClick}
                className="inline-flex items-center gap-1.5 text-xs font-bold bg-rose-600 hover:bg-rose-700 disabled:opacity-60 text-white px-3.5 py-2 rounded-lg transition shadow-xs"
              >
                <RefreshCw className={`w-3.5 h-3.5 ${replaying ? 'animate-spin' : ''}`} />
                <span>1-Click Replay Job</span>
              </button>
            </div>
          </div>

          {job.error_problem && (
            <pre className="text-[11px] font-mono bg-[#1B1637] text-emerald-200 p-3 rounded-lg overflow-x-auto">
              {JSON.stringify(job.error_problem, null, 2)}
            </pre>
          )}
        </div>
      )}

      {/* Event Timeline */}
      <div>
        <div className="text-xs font-bold text-[#1B1637] mb-2">
          Live State Transition Audit Log ({job.events.length})
        </div>
        <div className="max-h-48 overflow-y-auto divide-y divide-[#E4E2EC] border border-[#E4E2EC] rounded-xl bg-slate-50/40">
          {job.events.map((ev) => (
            <div key={ev.id} className="px-3.5 py-2 text-xs flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2 min-w-0">
                <span className="font-bold text-[10px] px-2 py-0.5 rounded bg-white border border-[#E4E2EC] text-[#2E2C8F]">
                  {ev.status}
                </span>
                <span className="text-[#1B1637] truncate">{ev.message}</span>
              </div>
              <span className="text-[11px] font-mono text-[#5B5875] shrink-0">
                {ev.worker_id ? `${ev.worker_id} • ` : ''}
                {new Date(ev.created_at).toLocaleTimeString()}
              </span>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
};
