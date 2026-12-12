import React, { useState } from 'react';
import {
  Activity,
  CheckCircle2,
  Copy,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  Zap,
} from 'lucide-react';
import {
  clearSandboxEvents,
  resetCircuitBreakers,
  updateSandboxMode,
  verifySandboxPayload,
} from '../lib/asyncApi';
import type {
  CircuitBreaker,
  SandboxMode,
  SandboxState,
  SandboxWebhookEvent,
  WebhookDelivery,
} from '../types';

interface WebhookSandboxPanelProps {
  sandboxState: SandboxState | null;
  circuitBreakers: CircuitBreaker[];
  deliveries: WebhookDelivery[];
  onRefresh: () => Promise<void>;
}

const MODE_OPTIONS: Array<{ mode: SandboxMode; label: string; desc: string }> = [
  { mode: 'healthy_200', label: 'Healthy (200 OK)', desc: 'Verify HMAC & return 200' },
  { mode: 'fail_500', label: 'Force 500 Error', desc: 'Trigger retries & circuit breaker' },
  { mode: 'timeout', label: 'Simulate Timeout', desc: 'Exceed 5s timeout window' },
  { mode: 'tamper_verify', label: 'Tamper Body Test', desc: 'Mutate payload to fail HMAC' },
];

export const WebhookSandboxPanel: React.FC<WebhookSandboxPanelProps> = ({
  sandboxState,
  circuitBreakers,
  deliveries,
  onRefresh,
}) => {
  const [selectedEvent, setSelectedEvent] = useState<SandboxWebhookEvent | null>(null);
  const [tamperCheckResult, setTamperCheckResult] = useState<{
    status: string;
    reason: string;
  } | null>(null);
  const [copied, setCopied] = useState(false);

  const activeEvent = selectedEvent || sandboxState?.events[0] || null;

  const handleModeSwitch = async (mode: SandboxMode) => {
    await updateSandboxMode(mode);
    await onRefresh();
  };

  const handleCopyUrl = () => {
    if (!sandboxState?.internal_webhook_url) return;
    navigator.clipboard?.writeText(sandboxState.internal_webhook_url);
    setCopied(true);
    setTimeout(() => setCopied(false), 1500);
  };

  const handleTestTamper = async (ev: SandboxWebhookEvent) => {
    const res = await verifySandboxPayload({
      raw_body: `${ev.raw_body} /* tampered */`,
      signature_header: ev.signature_header,
      signing_secret: sandboxState?.signing_secret,
    });
    setTamperCheckResult({ status: res.hmac_status, reason: res.reason });
  };

  const handleTestAuthentic = async (ev: SandboxWebhookEvent) => {
    const res = await verifySandboxPayload({
      raw_body: ev.raw_body,
      signature_header: ev.signature_header,
      signing_secret: sandboxState?.signing_secret,
    });
    setTamperCheckResult({ status: res.hmac_status, reason: res.reason });
  };

  return (
    <div className="space-y-6">
      {/* Delivery Attempt Ledger for Active Job */}
      <div className="bg-white border border-[#E4E2EC] rounded-2xl p-5 shadow-xs space-y-3">
        <div className="flex items-center justify-between">
          <div>
            <h3 className="text-sm font-extrabold text-[#1B1637]">
              Webhook Delivery Attempt Ledger
            </h3>
            <p className="text-xs text-[#5B5875]">
              Per-attempt HTTP status, latency, exponential backoff, and signature tracking
            </p>
          </div>
          <span className="text-xs font-bold px-2.5 py-1 rounded-full bg-slate-100 text-[#1B1637]">
            {deliveries.length} attempt{deliveries.length === 1 ? '' : 's'}
          </span>
        </div>

        {deliveries.length === 0 ? (
          <div className="text-xs text-[#5B5875] bg-slate-50 border border-[#E4E2EC] rounded-xl p-4 text-center">
            No webhook deliveries recorded for the selected job yet.
          </div>
        ) : (
          <div className="overflow-x-auto border border-[#E4E2EC] rounded-xl">
            <table className="w-full text-left text-xs">
              <thead className="bg-[#FAF7F0] text-[#5B5875] font-bold border-b border-[#E4E2EC]">
                <tr>
                  <th className="px-3 py-2">#</th>
                  <th className="px-3 py-2">Status</th>
                  <th className="px-3 py-2">HTTP</th>
                  <th className="px-3 py-2">Latency</th>
                  <th className="px-3 py-2">Endpoint</th>
                  <th className="px-3 py-2">Next Retry / Notes</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#E4E2EC]">
                {deliveries.map((d) => (
                  <tr key={d.id} className="hover:bg-slate-50/70">
                    <td className="px-3 py-2 font-mono font-bold">{d.attempt_number}</td>
                    <td className="px-3 py-2">
                      <span
                        className={`px-2 py-0.5 rounded-full font-bold text-[10px] ${
                          d.status === 'SUCCEEDED'
                            ? 'bg-emerald-50 text-emerald-700 border border-emerald-200'
                            : d.status === 'CIRCUIT_OPEN'
                            ? 'bg-amber-50 text-amber-800 border border-amber-200'
                            : 'bg-rose-50 text-rose-700 border border-rose-200'
                        }`}
                      >
                        {d.status}
                      </span>
                    </td>
                    <td className="px-3 py-2 font-mono">{d.http_status ?? '—'}</td>
                    <td className="px-3 py-2 font-mono">
                      {d.latency_ms != null ? `${d.latency_ms.toFixed(1)} ms` : '—'}
                    </td>
                    <td className="px-3 py-2 font-mono text-[11px] truncate max-w-[200px]">
                      {d.endpoint_key}
                    </td>
                    <td className="px-3 py-2 text-[#5B5875]">
                      {d.next_retry_at
                        ? `Next: ${new Date(d.next_retry_at).toLocaleTimeString()}`
                        : d.error_message || 'Delivered'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* Per-Endpoint Circuit Breakers */}
      <div className="bg-white border border-[#E4E2EC] rounded-2xl p-5 shadow-xs space-y-3">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2">
            <Zap className="w-4 h-4 text-[#2E2C8F]" />
            <div>
              <h3 className="text-sm font-extrabold text-[#1B1637]">
                Per-Endpoint Webhook Circuit Breakers
              </h3>
              <p className="text-xs text-[#5B5875]">
                Isolates failing tenant endpoints so healthy endpoints never stall
              </p>
            </div>
          </div>
          {circuitBreakers.length > 0 && (
            <button
              type="button"
              onClick={async () => {
                await resetCircuitBreakers();
                await onRefresh();
              }}
              className="inline-flex items-center gap-1 text-xs font-bold text-[#2E2C8F] hover:underline"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              <span>Reset All</span>
            </button>
          )}
        </div>

        {circuitBreakers.length === 0 ? (
          <div className="text-xs text-[#5B5875] bg-slate-50 border border-[#E4E2EC] rounded-xl p-3">
            No endpoint breakers recorded yet — submit a job with a webhook URL.
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
            {circuitBreakers.map((cb) => (
              <div
                key={cb.endpoint_key}
                className={`border rounded-xl p-3 text-xs space-y-1.5 ${
                  cb.state === 'OPEN'
                    ? 'bg-rose-50/70 border-rose-200'
                    : cb.state === 'HALF_OPEN'
                    ? 'bg-amber-50/70 border-amber-200'
                    : 'bg-emerald-50/60 border-emerald-200'
                }`}
              >
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono font-bold text-[#1B1637] truncate">
                    {cb.endpoint_key}
                  </span>
                  <span
                    className={`px-2 py-0.5 rounded-full text-[10px] font-extrabold ${
                      cb.state === 'OPEN'
                        ? 'bg-rose-600 text-white'
                        : cb.state === 'HALF_OPEN'
                        ? 'bg-amber-600 text-white'
                        : 'bg-emerald-600 text-white'
                    }`}
                  >
                    {cb.state}
                  </span>
                </div>
                <div className="text-[#5B5875] flex flex-wrap gap-3">
                  <span>Consecutive failures: {cb.consecutive_failures}</span>
                  <span>Successes: {cb.total_successes}</span>
                  {cb.cooldown_until && (
                    <span>Cooldown until: {new Date(cb.cooldown_until).toLocaleTimeString()}</span>
                  )}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Built-In Webhook Receiver Sandbox */}
      <div className="bg-white border border-[#E4E2EC] rounded-2xl p-5 shadow-xs space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <div className="flex items-center gap-2">
              <Activity className="w-4 h-4 text-[#2E2C8F]" />
              <h3 className="text-sm font-extrabold text-[#1B1637]">
                Built-In Webhook Receiver Sandbox
              </h3>
            </div>
            <p className="text-xs text-[#5B5875] mt-0.5">
              Inspect live signed payloads, verify Stripe-style HMAC-SHA256 signatures, and simulate failures
            </p>
          </div>

          <div className="flex items-center gap-2">
            {sandboxState && (
              <button
                type="button"
                onClick={handleCopyUrl}
                className="inline-flex items-center gap-1.5 text-xs font-mono bg-[#FAF7F0] border border-[#E4E2EC] px-3 py-1.5 rounded-lg text-[#1B1637] hover:bg-slate-100 transition"
              >
                <Copy className="w-3.5 h-3.5 text-[#2E2C8F]" />
                <span>{copied ? 'Copied URL!' : sandboxState.internal_webhook_url}</span>
              </button>
            )}
            <button
              type="button"
              onClick={async () => {
                await clearSandboxEvents();
                setSelectedEvent(null);
                setTamperCheckResult(null);
                await onRefresh();
              }}
              className="inline-flex items-center gap-1 text-xs font-semibold text-rose-700 bg-rose-50 border border-rose-200 px-2.5 py-1.5 rounded-lg hover:bg-rose-100 transition"
            >
              <Trash2 className="w-3.5 h-3.5" />
              <span>Clear</span>
            </button>
          </div>
        </div>

        {/* Simulation Mode Controls */}
        <div className="grid grid-cols-2 md:grid-cols-4 gap-2">
          {MODE_OPTIONS.map((opt) => {
            const active = sandboxState?.mode === opt.mode;
            return (
              <button
                key={opt.mode}
                type="button"
                onClick={() => handleModeSwitch(opt.mode)}
                className={`text-left p-2.5 rounded-xl border transition ${
                  active
                    ? 'bg-indigo-50 border-[#2E2C8F] ring-1 ring-[#2E2C8F]'
                    : 'bg-slate-50/70 border-[#E4E2EC] hover:bg-slate-100'
                }`}
              >
                <div className="text-xs font-extrabold text-[#1B1637]">{opt.label}</div>
                <div className="text-[11px] text-[#5B5875] mt-0.5">{opt.desc}</div>
              </button>
            );
          })}
        </div>

        {/* Incoming Events List + Payload / HMAC Inspector */}
        <div className="grid grid-cols-1 lg:grid-cols-5 gap-4">
          <div className="lg:col-span-2 border border-[#E4E2EC] rounded-xl divide-y divide-[#E4E2EC] max-h-80 overflow-y-auto">
            {!sandboxState || sandboxState.events.length === 0 ? (
              <div className="p-4 text-xs text-[#5B5875] text-center">
                No webhook deliveries received by Sandbox yet.
              </div>
            ) : (
              sandboxState.events.map((ev) => {
                const isSelected = activeEvent?.id === ev.id;
                const isValid = ev.hmac_status === 'VALID';
                return (
                  <button
                    key={ev.id}
                    type="button"
                    onClick={() => {
                      setSelectedEvent(ev);
                      setTamperCheckResult(null);
                    }}
                    className={`w-full text-left p-3 transition ${
                      isSelected ? 'bg-indigo-50/80' : 'hover:bg-slate-50'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span
                        className={`inline-flex items-center gap-1 text-[10px] font-extrabold px-2 py-0.5 rounded-full ${
                          isValid
                            ? 'bg-emerald-100 text-emerald-800'
                            : 'bg-rose-100 text-rose-800'
                        }`}
                      >
                        {isValid ? (
                          <ShieldCheck className="w-3 h-3" />
                        ) : (
                          <ShieldAlert className="w-3 h-3" />
                        )}
                        <span>{isValid ? 'Valid HMAC' : `Tampered (${ev.hmac_status})`}</span>
                      </span>
                      <span className="text-[11px] font-mono text-[#5B5875]">
                        HTTP {ev.simulated_http_status}
                      </span>
                    </div>
                    <div className="text-[11px] font-mono text-[#1B1637] mt-1 truncate">
                      job={ev.job_id || 'unknown'}
                    </div>
                    <div className="text-[10px] text-[#5B5875]">
                      {new Date(ev.received_at).toLocaleTimeString()}
                    </div>
                  </button>
                );
              })
            )}
          </div>

          <div className="lg:col-span-3 border border-[#E4E2EC] rounded-xl p-4 bg-slate-50/50 space-y-3">
            {!activeEvent ? (
              <div className="text-xs text-[#5B5875] py-10 text-center">
                Select an incoming webhook delivery to inspect headers, HMAC status, and JSON body.
              </div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    {activeEvent.hmac_status === 'VALID' ? (
                      <span className="inline-flex items-center gap-1.5 text-xs font-extrabold bg-emerald-100 text-emerald-800 px-3 py-1 rounded-full">
                        <CheckCircle2 className="w-4 h-4" />
                        <span>HMAC Valid</span>
                      </span>
                    ) : (
                      <span className="inline-flex items-center gap-1.5 text-xs font-extrabold bg-rose-100 text-rose-800 px-3 py-1 rounded-full">
                        <ShieldAlert className="w-4 h-4" />
                        <span>Tampered ({activeEvent.hmac_status})</span>
                      </span>
                    )}
                    <span className="text-xs text-[#5B5875]">{activeEvent.hmac_reason}</span>
                  </div>

                  <div className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => handleTestAuthentic(activeEvent)}
                      className="text-[11px] font-bold px-2.5 py-1 rounded-lg bg-emerald-50 text-emerald-700 border border-emerald-200 hover:bg-emerald-100"
                    >
                      Verify Raw Body
                    </button>
                    <button
                      type="button"
                      onClick={() => handleTestTamper(activeEvent)}
                      className="text-[11px] font-bold px-2.5 py-1 rounded-lg bg-rose-50 text-rose-700 border border-rose-200 hover:bg-rose-100"
                    >
                      Simulate Payload Tamper
                    </button>
                  </div>
                </div>

                {tamperCheckResult && (
                  <div
                    className={`text-xs px-3 py-2 rounded-lg border font-medium ${
                      tamperCheckResult.status === 'VALID'
                        ? 'bg-emerald-50 border-emerald-200 text-emerald-800'
                        : 'bg-rose-50 border-rose-200 text-rose-800'
                    }`}
                  >
                    Live Re-Verification: <strong>{tamperCheckResult.status}</strong> —{' '}
                    {tamperCheckResult.reason}
                  </div>
                )}

                <div className="text-[11px] font-mono bg-white border border-[#E4E2EC] p-2.5 rounded-lg break-all text-[#1B1637]">
                  <span className="font-bold text-[#2E2C8F]">X-Signature: </span>
                  {activeEvent.signature_header || '(missing)'}
                </div>

                <pre className="text-[11px] font-mono bg-[#1B1637] text-indigo-100 p-3 rounded-lg max-h-52 overflow-auto">
                  {activeEvent.parsed_json
                    ? JSON.stringify(activeEvent.parsed_json, null, 2)
                    : activeEvent.raw_body}
                </pre>
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
};
