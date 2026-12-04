"use client";

import Link from "next/link";
import { Suspense, useCallback, useEffect, useState } from "react";
import { SuggestionStatusChip } from "@/components/Contributions";
import { ListingForm, problem } from "@/components/ListingForm";
import { ErrorState, PageHeader, Skeleton, cx, useDocTitle } from "@/components/ui";
import { contributions, type AdminSuggestion, type SuggestionStatus } from "@/lib/api";
import { MODE_LABEL, sourceLabel, teamSize } from "@/lib/labels";
import { useNow, useSession } from "@/lib/session";
import { formatShort, relative } from "@/lib/time";

/** Phase 8.4: the queue of hackathons people suggested for everyone. */

type Filter = SuggestionStatus | "all";
const FILTERS: Array<[Filter, string]> = [
  ["pending", "Waiting"],
  ["approved", "Approved"],
  ["rejected", "Rejected"],
  ["all", "All"],
];
const DATE_LABELS: Array<[keyof AdminSuggestion["listing"], string]> = [
  ["registration_opens_at", "Registration opens"],
  ["registration_closes_at", "Registration closes"],
  ["submission_deadline", "Submission deadline"],
  ["starts_at", "Starts"],
  ["ends_at", "Ends"],
];

function Card({ s, onChanged }: { s: AdminSuggestion; onChanged: () => void }) {
  const { tz } = useSession();
  const now = useNow();
  const [editing, setEditing] = useState(false);
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const l = s.listing;
  const team = teamSize(l.team_size_min ?? null, l.team_size_max ?? null);
  const pending = s.status === "pending";

  const act = async (f: () => Promise<unknown>) => {
    setBusy(true);
    setError(null);
    try {
      await f();
      onChanged();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <li className="card px-5 py-4" aria-labelledby={`s-${s.id}`}>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h2 id={`s-${s.id}`} className="text-base font-semibold">
            {s.uid && s.status === "approved" ? (
              <Link href={`/hackathon/?uid=${encodeURIComponent(s.uid)}`} className="link">
                {l.title}
              </Link>
            ) : (
              l.title
            )}
          </h2>
          <p className="mt-0.5 text-xs text-muted">
            #{s.id} from {s.login ? `@${s.login}` : s.user_id} · {relative(s.created_at, now)}
            {s.credit ? " · wants credit" : " · no credit"}
          </p>
        </div>
        <SuggestionStatusChip status={s.status} />
      </div>

      {s.duplicates.length > 0 && (
        <div role="note" className="mt-3 rounded-lg border border-warm/30 bg-warm-soft px-4 py-2.5 text-sm">
          <p className="font-medium text-warm">May already be listed</p>
          <ul className="mt-1 space-y-0.5">
            {s.duplicates.map((d) => (
              <li key={d.uid}>
                <Link href={`/hackathon/?uid=${encodeURIComponent(d.uid)}`} className="link">
                  {d.title}
                </Link>{" "}
                <span className="text-xs text-muted">
                  ({sourceLabel(d.source)}: {d.why})
                </span>
              </li>
            ))}
          </ul>
        </div>
      )}

      {editing ? (
        <div className="mt-4">
          <ListingForm
            initial={l}
            tz={tz}
            idPrefix={`fix-${s.id}`}
            submitLabel="Save corrections"
            onCancel={() => setEditing(false)}
            onSubmit={async (listing) => {
              await contributions.correct(s.id, listing);
              setEditing(false);
              onChanged();
            }}
          />
        </div>
      ) : (
        <dl className="mt-3 grid gap-x-6 gap-y-1 text-sm sm:grid-cols-2">
          <div className="sm:col-span-2">
            <dt className="sr-only">Link</dt>
            <dd className="truncate">
              <a href={l.url} target="_blank" rel="noreferrer noopener" className="link">
                {l.url}
              </a>
            </dd>
          </div>
          {l.organizer && (
            <div>
              <dt className="inline text-muted">Organizer: </dt>
              <dd className="inline">{l.organizer}</dd>
            </div>
          )}
          <div>
            <dt className="inline text-muted">Mode: </dt>
            <dd className="inline">
              {l.mode && l.mode !== "unknown" ? MODE_LABEL[l.mode] : "Not given"}
              {l.location && ` · ${l.location}`}
            </dd>
          </div>
          {l.prize && (
            <div>
              <dt className="inline text-muted">Prize: </dt>
              <dd className="inline">{l.prize}</dd>
            </div>
          )}
          {team && (
            <div>
              <dt className="inline text-muted">Teams: </dt>
              <dd className="inline">{team}</dd>
            </div>
          )}
          {l.themes && l.themes.length > 0 && (
            <div>
              <dt className="inline text-muted">Themes: </dt>
              <dd className="inline">{l.themes.join(", ")}</dd>
            </div>
          )}
          {DATE_LABELS.map(([k, label]) =>
            l[k] ? (
              <div key={k}>
                <dt className="inline text-muted">{label}: </dt>
                <dd className="inline tabular-nums">{formatShort(l[k] as string, tz, now)}</dd>
              </div>
            ) : null,
          )}
        </dl>
      )}

      {s.reason && <p className="mt-3 text-sm">Reason: {s.reason}</p>}
      {s.reviewed_at && (
        <p className="mt-1 text-xs text-faint">
          Reviewed {relative(s.reviewed_at, now)}
          {s.reviewed_by && ` by ${s.reviewed_by}`}
        </p>
      )}

      {pending && !editing && (
        <div className="mt-4 flex flex-wrap items-center gap-2">
          <button type="button" className="btn-primary btn-sm" disabled={busy} onClick={() => act(() => contributions.approve(s.id))}>
            Approve
          </button>
          <button type="button" className="btn-secondary btn-sm" disabled={busy} onClick={() => setEditing(true)}>
            Edit
          </button>
          {rejecting ? (
            <form
              className="flex flex-wrap items-center gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                void act(() => contributions.reject(s.id, reason.trim()));
              }}
            >
              <label htmlFor={`reason-${s.id}`} className="sr-only">
                Reason (the suggester sees it)
              </label>
              <input
                id={`reason-${s.id}`}
                className="field py-1.5"
                maxLength={500}
                required
                placeholder="Reason (the suggester sees it)"
                value={reason}
                onChange={(e) => setReason(e.target.value)}
              />
              <button type="submit" className="btn-secondary btn-sm text-warm" disabled={busy || !reason.trim()}>
                Reject
              </button>
              <button type="button" className="btn-ghost btn-sm" onClick={() => setRejecting(false)}>
                Cancel
              </button>
            </form>
          ) : (
            <button type="button" className="btn-ghost btn-sm text-warm" disabled={busy} onClick={() => setRejecting(true)}>
              Reject…
            </button>
          )}
        </div>
      )}
      {error ? (
        <p role="alert" className="mt-2 text-sm text-warm">
          {problem(error)}
        </p>
      ) : null}
    </li>
  );
}

function Queue() {
  const [filter, setFilter] = useState<Filter>("pending");
  const [items, setItems] = useState<AdminSuggestion[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const load = useCallback(async () => {
    try {
      setItems((await contributions.queue(filter)).suggestions);
      setError(null);
    } catch (e) {
      setError(e);
    }
  }, [filter]);
  useEffect(() => {
    setItems(null);
    void load();
  }, [load]);

  return (
    <>
      <div role="group" aria-label="Show" className="mb-4 flex flex-wrap gap-1.5">
        {FILTERS.map(([f, label]) => (
          <button
            key={f}
            type="button"
            aria-pressed={filter === f}
            className={cx("btn-sm", filter === f ? "btn-primary" : "btn-secondary")}
            onClick={() => setFilter(f)}
          >
            {label}
          </button>
        ))}
      </div>
      {error ? (
        <ErrorState error={error} onRetry={load} />
      ) : !items ? (
        <Skeleton className="h-40 w-full rounded-xl" />
      ) : items.length === 0 ? (
        <div className="card px-5 py-8 text-center text-sm text-muted">
          {filter === "pending" ? "Nothing waiting for review." : "No suggestions here."}
        </div>
      ) : (
        <ul className="space-y-4" aria-label="Suggestions">
          {items.map((s) => (
            <Card key={s.id} s={s} onChanged={load} />
          ))}
        </ul>
      )}
    </>
  );
}

function Review() {
  const { me, loading } = useSession();
  if (loading || !me)
    return (
      <div className="space-y-3">
        <Skeleton className="h-8 w-48" />
        <Skeleton className="h-32 w-full" />
      </div>
    );
  if (!me.is_admin)
    return (
      <div className="card mx-auto max-w-lg px-6 py-10 text-center">
        <h1 className="text-lg font-semibold">Admins only</h1>
        <p className="mt-2 text-sm text-muted">This page is for the people who run this Logr server.</p>
      </div>
    );
  return (
    <>
      <PageHeader
        title="Suggested hackathons"
        subtitle="Approve to add one to the public list (credited to the suggester if they asked), or reject with a reason they will see."
        actions={
          <Link href="/admin/" className="btn-ghost">
            Back to Admin
          </Link>
        }
      />
      <Queue />
    </>
  );
}

export default function Page() {
  useDocTitle("Suggested hackathons");
  return (
    <Suspense fallback={null}>
      <Review />
    </Suspense>
  );
}
