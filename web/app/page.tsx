"use client";

import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { FILTER_KEYS, FilterBar, type Patch } from "@/components/FilterBar";
import { HackathonRow, HackathonRowSkeleton } from "@/components/HackathonRow";
import { IconCheck } from "@/components/icons";
import { Approx, EmptyState, ErrorState, InlineError, PageHeader, cx, useDocTitle } from "@/components/ui";
import { api, ApiError, SORTS, type HackathonList, type ListingOut, type SavedSearch, type Sort } from "@/lib/api";
import { SORT_LABEL } from "@/lib/labels";
import { useNow, useSession } from "@/lib/session";
import { formatShort } from "@/lib/time";

const PAGE = 25;
const PASSTHROUGH = ["q", "source", "mode", "theme", "region", "min_prize", "team_size", "within", "include_closed", "saved", "sort", "no_prefs",
  // Phase 8.2-8.3
  "kind", "country", "open_to", "free", "include_invite_only", "include_hidden", "new_only"];
const REPEATABLE = ["source", "mode", "theme", "kind"];

function apiQuery(sp: URLSearchParams, offset: number): Record<string, string | string[]> {
  const q: Record<string, string | string[]> = {};
  for (const k of PASSTHROUGH) {
    const all = sp.getAll(k).filter(Boolean);
    if (all.length) q[k] = all.length > 1 || REPEATABLE.includes(k) ? all : all[0];
  }
  q.limit = String(PAGE);
  q.offset = String(offset);
  return q;
}

/** "New since your last visit" (Phase 8.3). The first list request of a visit
 * (per browser tab, per user) is measured from the stored last look; its
 * `new_since` is kept for the rest of the visit, so "new" doesn't vanish while
 * browsing, and then this visit is recorded with POST /api/discover/seen.
 * Reading the list never records anything by itself. */
const sinceKey = (userId: string) => `logr.newSince:${userId}`;

function visitSince(userId: string | undefined): string | null | undefined {
  if (!userId) return undefined;
  try {
    return sessionStorage.getItem(sinceKey(userId)); // null: not recorded yet this visit
  } catch {
    return undefined; // no storage: measure from the stored marker each time
  }
}

function startVisit(userId: string, since: string | null) {
  try {
    sessionStorage.setItem(sinceKey(userId), since ?? "");
  } catch {
    return; // without storage, recording the visit would hide what's new on the next request
  }
  api.markSeen().catch(() => sessionStorage.removeItem(sinceKey(userId)));
}

function SortMenu({ sort, onChange }: { sort: string; onChange: (s: Sort) => void }) {
  return (
    <div className="flex items-center gap-2">
      <label htmlFor="sort-by" className="text-xs text-muted">
        Sort by
      </label>
      <select id="sort-by" className="field w-auto py-1 text-xs" value={sort} onChange={(e) => onChange(e.target.value as Sort)}>
        {SORTS.map((s) => (
          <option key={s} value={s}>
            {SORT_LABEL[s]}
          </option>
        ))}
      </select>
    </div>
  );
}

function SaveSearchForm({ data, onSaved }: { data: HackathonList; onSaved: () => void }) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState(data.saved ?? "");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  const [done, setDone] = useState<string | null>(null);
  const empty = Object.keys(data.filter).length === 0;

  if (!open)
    return (
      <div className="flex items-center gap-2">
        {done && (
          <span className="inline-flex items-center gap-1 text-xs text-good" role="status">
            <IconCheck width={14} height={14} /> Saved as “{done}”
          </span>
        )}
        <button
          type="button"
          className="btn-ghost btn-sm"
          disabled={empty}
          title={empty ? "Set at least one filter to save a search" : undefined}
          onClick={() => {
            setOpen(true);
            setDone(null);
          }}
        >
          Save this search
        </button>
      </div>
    );

  return (
    <form
      className="flex flex-wrap items-start gap-2"
      onSubmit={async (e) => {
        e.preventDefault();
        const n = name.trim().toLowerCase();
        if (!n) return;
        setBusy(true);
        setErr(null);
        try {
          await api.saveSearch(n, data.filter);
          setDone(n);
          setOpen(false);
          onSaved();
        } catch (e2) {
          setErr(e2);
        } finally {
          setBusy(false);
        }
      }}
    >
      <div>
        <label htmlFor="save-name" className="sr-only">
          Name for this search
        </label>
        <input
          id="save-name"
          autoFocus
          className="field w-44 py-1.5"
          placeholder="e.g. blr-ai"
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        <InlineError error={err} />
      </div>
      <button type="submit" className="btn-primary btn-sm mt-0.5" disabled={busy || !name.trim()}>
        {busy ? "Saving…" : "Save"}
      </button>
      <button type="button" className="btn-ghost btn-sm mt-0.5" onClick={() => setOpen(false)}>
        Cancel
      </button>
    </form>
  );
}

function Discover() {
  const sp = useSearchParams();
  const router = useRouter();
  const pathname = usePathname();
  const { tz, signedIn, me, loading: sessionLoading } = useSession();
  const userId = me?.user?.id;
  const now = useNow();
  const key = sp.toString();

  const [data, setData] = useState<HackathonList | null>(null);
  const [items, setItems] = useState<ListingOut[]>([]);
  const [loading, setLoading] = useState(true);
  const [more, setMore] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [moreError, setMoreError] = useState<unknown>(null);
  const [searches, setSearches] = useState<SavedSearch[] | null>(null);
  const reqId = useRef(0);

  const load = useCallback(async () => {
    const id = ++reqId.current;
    setLoading(true);
    setError(null);
    try {
      const since = visitSince(userId);
      const res = await api.hackathons({ ...apiQuery(new URLSearchParams(key), 0), new_since: since || undefined });
      if (userId && since === null && visitSince(userId) === null) startVisit(userId, res.new_since);
      if (id !== reqId.current) return;
      setData(res);
      setItems(res.items);
    } catch (e) {
      if (id === reqId.current) setError(e);
    } finally {
      if (id === reqId.current) setLoading(false);
    }
  }, [key, userId]);

  // Wait for /api/me so a signed-in user's default search and tracked stars apply.
  useEffect(() => {
    if (!sessionLoading) void load();
  }, [load, sessionLoading]);

  const loadSearches = useCallback(() => {
    api.searches().then(setSearches, () => setSearches(null));
  }, []);
  useEffect(() => {
    if (signedIn) loadSearches();
  }, [signedIn, loadSearches]);

  const update = useCallback(
    (patch: Patch) => {
      const next = new URLSearchParams(key);
      for (const [k, v] of Object.entries(patch)) {
        next.delete(k);
        if (Array.isArray(v)) v.forEach((x) => next.append(k, x));
        else if (v) next.set(k, v);
      }
      const qs = next.toString();
      router.replace(qs ? `${pathname}?${qs}` : pathname, { scroll: false });
    },
    [key, pathname, router],
  );

  const loadMore = async () => {
    if (!data) return;
    setMore(true);
    setMoreError(null);
    try {
      const res = await api.hackathons({
        ...apiQuery(new URLSearchParams(key), items.length),
        new_since: visitSince(userId) || undefined,
      });
      setItems((prev) => {
        const seen = new Set(prev.map((h) => h.uid));
        return [...prev, ...res.items.filter((h) => !seen.has(h.uid))];
      });
      setData((d) => (d ? { ...d, total: res.total } : res));
    } catch (e) {
      setMoreError(e);
    } finally {
      setMore(false);
    }
  };

  const onTracked = (uid: string, s: ListingOut["tracked_status"]) =>
    setItems((prev) => prev.map((h) => (h.uid === uid ? { ...h, tracked_status: s } : h)));

  // "Not interested" (Phase 8.3): the row stays in place, shrunk, with Undo.
  const [hideError, setHideError] = useState<unknown>(null);
  const setHidden = async (uid: string, hidden: boolean) => {
    setHideError(null);
    try {
      await (hidden ? api.hide(uid) : api.unhide(uid));
      setItems((prev) => prev.map((h) => (h.uid === uid ? { ...h, hidden } : h)));
    } catch (e) {
      setHideError(e);
    }
  };
  const newOnly = sp.get("new_only") === "true";

  const sort = sp.get("sort") ?? "deadline";
  const defaultApplied = data?.saved && !sp.get("saved");
  const activeSaved = searches?.find((s) => s.name === data?.saved);

  return (
    <>
      <PageHeader
        title="Discover"
        subtitle="Open hackathons across Devpost, Devfolio, Unstop, Hack2skill and Luma, soonest deadline first."
        actions={signedIn && <Link href="/add/" className="btn-secondary">Add a hackathon</Link>}
      />
      <FilterBar params={sp as unknown as URLSearchParams} onChange={update} savedSearches={searches} signedIn={signedIn} />

      {defaultApplied && (
        <div className="mt-4 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg bg-accent-soft px-4 py-2.5 text-sm">
          <span>
            Showing your default search <strong className="font-semibold">{data.saved}</strong>
            {activeSaved && <span className="text-muted"> · {activeSaved.description}</span>}
          </span>
          <button type="button" className="link text-sm" onClick={() => update({ no_prefs: "1" })}>
            Show everything
          </button>
        </div>
      )}

      <div className="mb-3 mt-6 flex flex-wrap items-center justify-between gap-3">
        <p className="text-sm text-muted" aria-live="polite">
          {loading && !data ? (
            "Loading…"
          ) : data ? (
            <>
              <span className="font-semibold text-ink tabular-nums">{data.total.toLocaleString()}</span>{" "}
              {data.total === 1 ? "hackathon" : "hackathons"}
              {data.saved && sp.get("saved") && (
                <>
                  {" "}
                  in <span className="font-medium text-ink">{data.saved}</span>
                </>
              )}
            </>
          ) : null}
        </p>
        <div className="flex flex-wrap items-center gap-2">
          {signedIn && data && (data.new_count > 0 || newOnly) && (
            <button
              type="button"
              aria-pressed={newOnly}
              title={data.new_since ? `First seen since ${formatShort(data.new_since, tz, now)}` : undefined}
              onClick={() => update({ new_only: newOnly ? null : "true" })}
              className={cx("chip border", newOnly ? "border-accent/40 bg-accent-soft text-accent" : "border-line bg-surface text-muted hover:text-ink")}
            >
              {newOnly ? "Showing only new" : `${data.new_count.toLocaleString()} new since your last visit`}
            </button>
          )}
          {signedIn && data && <SaveSearchForm key={key} data={data} onSaved={loadSearches} />}
          <SortMenu sort={sort} onChange={(s) => update({ sort: s === "deadline" ? null : s })} />
        </div>
      </div>
      <InlineError error={hideError} />
      {sort === "for_you" && data?.sort_note && (
        <p className="mb-3 rounded-lg bg-accent-soft px-4 py-2.5 text-sm" role="status">
          {data.sort_note}
        </p>
      )}

      {error ? (
        <ErrorState error={error} onRetry={load} />
      ) : loading && !items.length ? (
        <ul className="card divide-y divide-line overflow-hidden" aria-busy>
          {Array.from({ length: 6 }, (_, i) => (
            <HackathonRowSkeleton key={i} />
          ))}
        </ul>
      ) : items.length === 0 ? (
        <EmptyState
          title="No hackathons match these filters"
          action={
            <button type="button" className="btn-secondary" onClick={() => update({ ...Object.fromEntries(FILTER_KEYS.map((k) => [k, null])), new_only: null, saved: null, no_prefs: "1" })}>
              Clear filters
            </button>
          }
        >
          Try widening the deadline window, removing a source, or including closed hackathons.
        </EmptyState>
      ) : (
        <>
          <ul className={cx("card divide-y divide-line overflow-hidden transition-opacity", loading && "opacity-60")} aria-busy={loading}>
            {items.map((h) => (
              <HackathonRow
                key={h.uid}
                h={h}
                tz={tz}
                now={now}
                onTracked={onTracked}
                onHide={signedIn ? (uid) => void setHidden(uid, true) : undefined}
                onUnhide={signedIn ? (uid) => void setHidden(uid, false) : undefined}
                collapseHidden={sp.get("include_hidden") !== "true"}
              />
            ))}
            {more && <HackathonRowSkeleton />}
          </ul>
          <div className="mt-6 flex flex-col items-center gap-2">
            {data && items.length < data.total && (
              <button type="button" className="btn-secondary" onClick={loadMore} disabled={more}>
                {more ? "Loading…" : `Load more (${(data.total - items.length).toLocaleString()} left)`}
              </button>
            )}
            <InlineError error={moreError instanceof ApiError ? moreError : null} />
            <p className="text-xs text-faint">
              <Approx /> marks an approximate time: the source doesn&apos;t publish it exactly. Times shown in {tz}.
            </p>
          </div>
        </>
      )}
    </>
  );
}

export default function Page() {
  useDocTitle("Discover");
  return (
    <Suspense fallback={null}>
      <Discover />
    </Suspense>
  );
}
