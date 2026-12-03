"use client";

import { useCallback, useEffect, useState } from "react";
import { api, ApiError, type SyncStatus } from "@/lib/api";
import { sourceLabel } from "@/lib/labels";
import { useNow, useSession } from "@/lib/session";
import { formatShort, parse, relative } from "@/lib/time";
import { IconRefresh } from "./icons";
import { ErrorState, InlineError, Skeleton, cx } from "./ui";

/** The latest sync run per source, with "Sync now" for admins (Settings and Admin pages). */
export function SyncPanel() {
  const { me, tz } = useSession();
  const now = useNow(15_000);
  const [status, setStatus] = useState<SyncStatus | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [startError, setStartError] = useState<unknown>(null);
  const [starting, setStarting] = useState(false);

  const load = useCallback(async () => {
    try {
      setStatus(await api.syncStatus());
      setError(null);
    } catch (e) {
      setError(e);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    if (!status?.running) return;
    const t = setInterval(load, 3000);
    return () => clearInterval(t);
  }, [status?.running, load]);

  const start = async () => {
    setStarting(true);
    setStartError(null);
    try {
      await api.startSync();
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 409)) setStartError(e); // 409: already running
    } finally {
      setStarting(false);
      await load();
    }
  };

  const num = (n: number | null) => (n == null ? "—" : n.toLocaleString());

  return (
    <section aria-labelledby="sync-h" className="mt-10">
      <div className="mb-3 flex flex-wrap items-end justify-between gap-3">
        <div>
          <h2 id="sync-h" className="text-lg font-semibold tracking-tight">
            Sync
          </h2>
          <p className="text-sm text-muted">The latest run for each source.</p>
        </div>
        <div className="flex items-center gap-3">
          {status?.running && (
            <span className="inline-flex items-center gap-2 text-sm text-accent" role="status">
              <span className="relative flex h-2 w-2">
                <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-accent opacity-60" />
                <span className="relative inline-flex h-2 w-2 rounded-full bg-accent" />
              </span>
              Syncing…
            </span>
          )}
          {me?.is_admin && (
            <button type="button" className="btn-primary" disabled={starting || !!status?.running} onClick={start}>
              <IconRefresh width={15} height={15} className={cx(status?.running && "animate-spin")} />
              Sync now
            </button>
          )}
        </div>
      </div>
      <InlineError error={startError} />
      {error ? (
        <ErrorState error={error} onRetry={load} />
      ) : !status ? (
        <Skeleton className="h-48 w-full rounded-xl" />
      ) : status.runs.length === 0 ? (
        <div className="card px-5 py-8 text-center text-sm text-muted">No sync has run yet.</div>
      ) : (
        <div className="card overflow-x-auto">
          <table className="w-full min-w-[40rem] text-left text-sm">
            <thead className="border-b border-line bg-sunken/60 text-xs text-faint">
              <tr>
                <th scope="col" className="px-5 py-2.5 font-medium">
                  Source
                </th>
                <th scope="col" className="px-3 py-2.5 font-medium">
                  Finished
                </th>
                <th scope="col" className="px-3 py-2.5 text-right font-medium">
                  Fetched
                </th>
                <th scope="col" className="px-3 py-2.5 text-right font-medium">
                  New
                </th>
                <th scope="col" className="px-3 py-2.5 text-right font-medium">
                  Updated
                </th>
                <th scope="col" className="px-3 py-2.5 text-right font-medium">
                  Details
                </th>
                <th scope="col" className="px-3 py-2.5 text-right font-medium">
                  Delisted
                </th>
                <th scope="col" className="px-5 py-2.5 font-medium">
                  Result
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {status.runs.map((r) => {
                const when = r.finished_at ?? r.started_at;
                const stale = parse(when) && now.getTime() - parse(when)!.getTime() > 36 * 3600_000;
                return (
                  <tr key={r.source}>
                    <th scope="row" className="px-5 py-3 font-medium">
                      {sourceLabel(r.source)}
                    </th>
                    <td className="px-3 py-3 tabular-nums">
                      {when ? (
                        <span title={formatShort(when, tz, now)} className={cx(stale ? "text-warm" : "text-muted")}>
                          {r.finished_at ? relative(r.finished_at, now) : "running"}
                        </span>
                      ) : (
                        "—"
                      )}
                    </td>
                    <td className="px-3 py-3 text-right tabular-nums">{num(r.fetched)}</td>
                    <td className="px-3 py-3 text-right tabular-nums">{num(r.created)}</td>
                    <td className="px-3 py-3 text-right tabular-nums">{num(r.updated)}</td>
                    <td className="px-3 py-3 text-right tabular-nums">
                      {num(r.enriched)}
                      {!!r.enrich_errors && <span className="ml-1 text-xs text-warm">({r.enrich_errors} failed)</span>}
                    </td>
                    <td className="px-3 py-3 text-right tabular-nums">{num(r.delisted)}</td>
                    <td className="max-w-[16rem] px-5 py-3">
                      {r.error ? (
                        <span className="block truncate text-warm" title={r.error}>
                          {r.error}
                        </span>
                      ) : r.finished_at ? (
                        <span className="text-good">OK</span>
                      ) : (
                        <span className="text-accent">In progress</span>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
