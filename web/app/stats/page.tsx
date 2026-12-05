"use client";

import Link from "next/link";
import { Suspense, useCallback, useEffect, useState, type ReactNode } from "react";
import { EmptyState, ErrorState, PageHeader, PageSection, RequireUser, Skeleton, cx, useDocTitle } from "@/components/ui";
import { ApiError, stats as statsApi, type Source, type Status, type StatsOut } from "@/lib/api";
import { SOURCE_LABEL, STATUS_LABEL } from "@/lib/labels";
import { useSession } from "@/lib/session";
import { useWorkspace } from "@/lib/workspace";
import { formatDate } from "@/lib/time";

// Every number on this page is written out as text; the bars beside them are
// decoration (aria-hidden), and no meaning is carried by colour alone: each
// series sits in its own labelled column.

function statusLabel(s: string): string {
  return STATUS_LABEL[s as Status] ?? s.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
}

function sourceLabel(s: string): string {
  return SOURCE_LABEL[s as Source] ?? s;
}

function monthName(ym: string): string {
  const [y, m] = ym.split("-").map(Number);
  return new Intl.DateTimeFormat(undefined, { month: "short", year: "numeric", timeZone: "UTC" }).format(Date.UTC(y, m - 1, 1));
}

function amount(n: number): string {
  return new Intl.NumberFormat(undefined, { maximumFractionDigits: Number.isInteger(n) ? 0 : 2 }).format(n);
}

/** A horizontal bar for a value out of `max`: decoration next to the number. */
function Bar({ value, max, className }: { value: number; max: number; className?: string }) {
  const w = max > 0 ? Math.max(value > 0 ? 2 : 0, Math.round((value / max) * 100)) : 0;
  return (
    <svg aria-hidden focusable="false" viewBox="0 0 100 6" preserveAspectRatio="none" className="h-1.5 w-full max-w-[8rem] overflow-visible">
      <rect x="0" y="0" width="100" height="6" rx="3" className="fill-sunken" />
      {w > 0 && <rect x="0" y="0" width={w} height="6" rx="3" className={className ?? "fill-accent"} />}
    </svg>
  );
}

function NumberCell({ value, max, className }: { value: number; max: number; className?: string }) {
  return (
    <td className="px-3 py-2">
      <div className="flex items-center gap-3">
        <span className="w-8 shrink-0 text-right tabular-nums">{value}</span>
        <Bar value={value} max={max} className={className} />
      </div>
    </td>
  );
}

function Tile({ label, value, note }: { label: string; value: ReactNode; note?: ReactNode }) {
  return (
    <div className="card px-4 py-3">
      <dt className="text-xs font-medium uppercase tracking-wider text-muted">{label}</dt>
      <dd className="mt-1 text-2xl font-semibold tabular-nums text-ink">{value}</dd>
      {note && <dd className="mt-0.5 text-xs text-muted">{note}</dd>}
    </div>
  );
}

function Table({ caption, head, children }: { caption: string; head: string[]; children: ReactNode }) {
  return (
    <div className="card overflow-x-auto">
      <table className="w-full text-left text-sm">
        <caption className="sr-only">{caption}</caption>
        <thead className="border-b border-line text-xs text-muted">
          <tr>
            {head.map((h, i) => (
              <th key={h} scope="col" className={cx("px-3 py-2 font-medium", i > 0 && "min-w-[9rem]")}>
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-line">{children}</tbody>
      </table>
    </div>
  );
}

function Ranked({
  id,
  title,
  column,
  rows,
  empty,
  label,
}: {
  id: string;
  title: string;
  column: string;
  rows: { name: string; count: number }[];
  empty: string;
  label: (n: string) => string;
}) {
  const max = Math.max(0, ...rows.map((r) => r.count));
  return (
    <PageSection id={id} title={title}>
      {rows.length === 0 ? (
        <p className="text-sm text-muted">{empty}</p>
      ) : (
        <Table caption={`${title}, by hackathons entered`} head={[column, "Hackathons entered"]}>
          {rows.map((r) => (
            <tr key={r.name}>
              <th scope="row" className="px-3 py-2 font-normal text-ink">
                {label(r.name)}
              </th>
              <NumberCell value={r.count} max={max} />
            </tr>
          ))}
        </Table>
      )}
    </PageSection>
  );
}

function StatsView({ s, tz }: { s: StatsOut; tz: string }) {
  const statusRows = s.by_status.filter((b) => b.count > 0);
  const statusMax = Math.max(0, ...statusRows.map((b) => b.count));
  const monthMax = Math.max(0, ...s.months.flatMap((m) => [m.entered, m.submitted, m.finished]));
  const rate = s.submission_rate === null ? null : Math.round(s.submission_rate * 100);
  const onlyUsd = s.prizes.totals.length === 1 && s.prizes.totals[0].currency === "USD";
  return (
    <div className="space-y-10">
      <section aria-labelledby="summary-h">
        <h2 id="summary-h" className="sr-only">
          Summary
        </h2>
        <dl className="grid grid-cols-2 gap-3 md:grid-cols-4">
          <Tile label="Tracked" value={s.total} />
          <Tile label="Entered" value={s.entered} note="registered or further" />
          <Tile
            label="Submitted"
            value={s.submitted}
            note={rate === null ? "nothing entered yet" : `${rate}% of those entered`}
          />
          <Tile label="Won" value={s.wins} note={s.finished ? `${s.finished} finished` : undefined} />
        </dl>
      </section>

      <PageSection id="months-h" title="Month by month" subtitle={`When each hackathon was first entered, submitted and finished, in ${tz}.`}>
        <Table caption={`Hackathons entered, submitted and finished each month, in ${tz}`} head={["Month", "Entered", "Submitted", "Finished"]}>
          {[...s.months].reverse().map((m) => (
            <tr key={m.month}>
              <th scope="row" className="whitespace-nowrap px-3 py-2 font-normal text-ink">
                {monthName(m.month)}
              </th>
              <NumberCell value={m.entered} max={monthMax} />
              <NumberCell value={m.submitted} max={monthMax} className="fill-good" />
              <NumberCell value={m.finished} max={monthMax} className="fill-muted" />
            </tr>
          ))}
        </Table>
      </PageSection>

      <PageSection id="status-h" title="By status" subtitle="Where each tracked hackathon is now.">
        <Table caption="Tracked hackathons by status" head={["Status", "Hackathons"]}>
          {statusRows.map((b) => (
            <tr key={b.status}>
              <th scope="row" className="px-3 py-2 font-normal text-ink">
                {statusLabel(b.status)}
              </th>
              <NumberCell value={b.count} max={statusMax} />
            </tr>
          ))}
        </Table>
      </PageSection>

      <PageSection id="wins-h" title="Wins and placements">
        {s.placements.length === 0 ? (
          <p className="text-sm text-muted">
            No results yet. When you mark a hackathon Won, or record a placement or a prize on it, it shows here.
          </p>
        ) : (
          <>
            <Table caption="Wins and placements, latest results first" head={["Hackathon", "Result", "Prize", "Payout"]}>
              {s.placements.map((p) => (
                <tr key={p.uid}>
                  <th scope="row" className="px-3 py-2 font-normal">
                    {p.title ? (
                      <Link href={`/hackathon/?uid=${encodeURIComponent(p.uid)}`} className="text-ink hover:underline">
                        {p.title}
                      </Link>
                    ) : (
                      <span className="text-muted">{p.uid}</span>
                    )}
                    {p.results_at && <span className="block text-xs text-muted">Results {formatDate(p.results_at, tz)}</span>}
                  </th>
                  <td className="px-3 py-2">{p.placement || statusLabel(p.status)}</td>
                  <td className="px-3 py-2">{p.prize_won || <span className="text-faint">None recorded</span>}</td>
                  <td className="px-3 py-2">
                    {p.payout_status === "paid" ? "Paid" : p.payout_status === "pending" ? "Waiting for payment" : <span className="text-faint">—</span>}
                  </td>
                </tr>
              ))}
            </Table>
            {(s.prizes.totals.length > 0 || s.prizes.unparsed > 0) && (
              <div className="mt-4 text-sm">
                <h3 className="font-medium text-ink">Prize money</h3>
                {s.prizes.totals.length > 0 && (
                  <ul className="mt-1 flex flex-wrap gap-x-4 gap-y-1">
                    {s.prizes.totals.map((t) => (
                      <li key={t.currency} className="tabular-nums">
                        {t.currency} {amount(t.amount)}
                      </li>
                    ))}
                  </ul>
                )}
                <p className="mt-1 text-muted">
                  {s.prizes.approx_usd !== null && !onlyUsd && <>About USD {amount(Math.round(s.prizes.approx_usd))} in all. </>}
                  {s.prizes.unparsed > 0 && <>{s.prizes.unparsed} prize{s.prizes.unparsed === 1 ? "" : "s"} without an amount. </>}
                  {s.prizes.pending + s.prizes.paid > 0 && (
                    <>
                      Payouts: {s.prizes.paid} paid, {s.prizes.pending} waiting.
                    </>
                  )}
                </p>
              </div>
            )}
          </>
        )}
      </PageSection>

      <div className="grid gap-10 md:grid-cols-2">
        <Ranked
          id="sources-h"
          title="Sources you enter most"
          column="Source"
          rows={s.sources}
          label={sourceLabel}
          empty="Once you register for a hackathon, where it was listed counts here."
        />
        <Ranked
          id="themes-h"
          title="Themes you enter most"
          column="Theme"
          rows={s.themes}
          label={(n) => n}
          empty="Once you register for a hackathon, its themes count here."
        />
      </div>
    </div>
  );
}

function StatsPage() {
  const { tz } = useSession();
  // The board picked in the switcher (Phase 9.2), like My hackathons: the
  // request carries it (lib/api.ts), and picking another remounts this page.
  const { current } = useWorkspace();
  const [data, setData] = useState<StatsOut | null>(null);
  const [error, setError] = useState<unknown>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      setData(await statsApi.get({ tz }));
    } catch (e) {
      setError(e);
    }
  }, [tz]);
  useEffect(() => {
    void load();
  }, [load]);

  if (error) {
    if (error instanceof ApiError && error.status === 401) return <RequireUser what="see your stats" unauthorized>{null}</RequireUser>;
    return <ErrorState error={error} onRetry={load} />;
  }
  return (
    <>
      <PageHeader
        title="Stats"
        subtitle={
          data?.scope === "workspace"
            ? `${current?.name ? `“${current.name}”` : "This workspace"}'s record, from its shared board.`
            : "Your record, from the hackathons on your own board."
        }
        actions={
          <Link href="/mine/" className="btn-secondary">
            My hackathons
          </Link>
        }
      />
      {data === null ? (
        <div className="space-y-6" aria-label="loading">
          <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
            {Array.from({ length: 4 }, (_, i) => (
              <Skeleton key={i} className="h-20 w-full rounded-xl" />
            ))}
          </div>
          <Skeleton className="h-64 w-full rounded-xl" />
        </div>
      ) : data.total === 0 ? (
        <EmptyState
          title="Nothing to count yet"
          action={
            <Link href="/" className="btn-primary">
              Browse hackathons
            </Link>
          }
        >
          Track a hackathon and move it along as you register, submit and finish: your record builds up here.
        </EmptyState>
      ) : (
        <StatsView s={data} tz={data.tz} />
      )}
    </>
  );
}

export default function Page() {
  useDocTitle("Stats");
  return (
    <Suspense fallback={null}>
      <RequireUser what="see your stats">
        <StatsPage />
      </RequireUser>
    </Suspense>
  );
}
