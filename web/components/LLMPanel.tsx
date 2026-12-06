"use client";

import { useCallback, useEffect, useState } from "react";
import { llmAdminApi, type LLMStatus } from "@/lib/api";
import { ErrorState, Skeleton, cx } from "./ui";

const usd = (n: number) => `$${n < 1 ? n.toFixed(4) : n.toFixed(2)}`;

/** Phase 10.1: the AI provider that reads hackathons from text: settings, this month's cost, usage (Admin page). */
export function LLMPanel() {
  const [status, setStatus] = useState<LLMStatus | null>(null);
  const [error, setError] = useState<unknown>(null);

  const load = useCallback(async () => {
    try {
      setStatus(await llmAdminApi.status());
      setError(null);
    } catch (e) {
      setError(e);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  const s = status?.settings;
  const m = status?.month;
  const share = m && m.budget_usd ? Math.min(1, m.spent_usd / m.budget_usd) : 0;
  return (
    <section aria-labelledby="llm-h" className="mt-10">
      <div className="mb-3">
        <h2 id="llm-h" className="text-lg font-semibold tracking-tight">
          Reading hackathons from text
        </h2>
        <p className="text-sm text-muted">The AI provider, this month&apos;s cost and its use. The key is never shown.</p>
      </div>
      {error ? (
        <ErrorState error={error} onRetry={load} />
      ) : !status || !m ? (
        <Skeleton className="h-32 w-full rounded-xl" />
      ) : !s ? (
        <div className="card px-5 py-6 text-sm text-muted">
          Off on this server. Set LOGR_LLM_PROVIDER, LOGR_LLM_MODEL and the rest (docs/DEPLOY.md) to turn it on.
        </div>
      ) : (
        <div className="card divide-y divide-line text-sm">
          <dl className="grid gap-x-6 gap-y-2 px-5 py-4 sm:grid-cols-2">
            <div>
              <dt className="text-xs text-faint">Provider</dt>
              <dd>
                {s.provider} · <span className="break-all">{s.base_url}</span>
              </dd>
            </div>
            <div>
              <dt className="text-xs text-faint">Model</dt>
              <dd className="break-all">
                {s.model}
                {s.fallback_model && <span className="text-muted"> (fallback {s.fallback_model})</span>}
              </dd>
            </div>
            <div>
              <dt className="text-xs text-faint">Output format</dt>
              <dd>
                {s.json_mode}; API key {s.api_key}
              </dd>
            </div>
            <div>
              <dt className="text-xs text-faint">Limits</dt>
              <dd>
                {s.user_daily} a day per person; {s.max_input_tokens.toLocaleString()} input tokens
              </dd>
            </div>
          </dl>
          <div className="px-5 py-4">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
              <span>
                This month: <span className="font-medium tabular-nums">{usd(m.spent_usd)}</span>
                {m.budget_usd != null && <span className="text-muted"> of {usd(m.budget_usd)}</span>}
              </span>
              {m.paused && (
                <span role="status" className="rounded bg-warm-soft px-1.5 py-0.5 text-xs text-warm">
                  Paused: the budget is reached
                </span>
              )}
            </div>
            <div className="mt-2 h-2 overflow-hidden rounded bg-sunken" aria-hidden>
              <div className={cx("h-full", m.paused ? "bg-warm" : "bg-accent")} style={{ width: `${share * 100}%` }} />
            </div>
          </div>
          {status.formats.length > 0 && (
            <ul className="px-5 py-3 text-xs text-muted">
              {status.formats.map((f) => (
                <li key={`${f.base_url} ${f.model}`}>
                  {f.model}: <span className="font-medium text-ink">{f.json_mode}</span> works at {f.base_url}
                </li>
              ))}
            </ul>
          )}
          {status.days.length > 0 && (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[32rem] text-left text-sm">
                <thead className="bg-sunken/60 text-xs text-faint">
                  <tr>
                    <th scope="col" className="px-5 py-2 font-medium">Day (UTC)</th>
                    <th scope="col" className="px-3 py-2 text-right font-medium">Requests</th>
                    <th scope="col" className="px-3 py-2 text-right font-medium">From cache</th>
                    <th scope="col" className="px-3 py-2 text-right font-medium">Failed</th>
                    <th scope="col" className="px-3 py-2 text-right font-medium">Tokens in / out</th>
                    <th scope="col" className="px-5 py-2 text-right font-medium">Cost</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-line tabular-nums">
                  {status.days.map((d) => (
                    <tr key={d.day}>
                      <th scope="row" className="px-5 py-2 font-normal">{d.day}</th>
                      <td className="px-3 py-2 text-right">{d.requests}</td>
                      <td className="px-3 py-2 text-right">{d.cached}</td>
                      <td className="px-3 py-2 text-right">{d.failed}</td>
                      <td className="px-3 py-2 text-right">
                        {d.input_tokens.toLocaleString()} / {d.output_tokens.toLocaleString()}
                      </td>
                      <td className="px-5 py-2 text-right">{usd(d.cost_usd)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
