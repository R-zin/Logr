"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { contributions, type ListingOut, type Suggestion, type SuggestionStatus } from "@/lib/api";
import { useSession } from "@/lib/session";
import { formatShort, relative } from "@/lib/time";
import { ListingForm, listingIn, problem } from "./ListingForm";
import { ErrorState, Skeleton, cx } from "./ui";

/** Phase 8.4 pieces: badges for listings added by hand and community ones,
 * the owner's panel (edit, delete, suggest for everyone), the suggester's
 * list of suggestions, and an admin's take-down button. */

export function OwnedBadge() {
  return (
    <span className="chip bg-accent-soft text-[11px] font-medium text-accent" title="Only you can see this hackathon">
      Added by you
    </span>
  );
}

export function SuggestedBy({ login }: { login: string }) {
  return <span className="text-xs text-muted">Suggested by @{login}</span>;
}

const STATUS_TEXT: Record<SuggestionStatus, string> = {
  pending: "Waiting for review",
  approved: "Approved",
  rejected: "Not approved",
};

export function SuggestionStatusChip({ status }: { status: SuggestionStatus }) {
  return (
    <span
      className={cx(
        "chip text-[11px] font-medium",
        status === "approved" ? "bg-good-soft text-good" : status === "rejected" ? "bg-warm-soft text-warm" : "bg-sunken text-muted",
      )}
    >
      {STATUS_TEXT[status]}
    </span>
  );
}

/** Credit shows a GitHub user name. A Google account's login is its email
 * address, which Logr never shows, so it can't be credited. */
export function useCanCredit(): boolean {
  return useSession().me?.user?.provider === "github";
}

export function CreditChoice({ credit, setCredit, id }: { credit: boolean; setCredit: (v: boolean) => void; id: string }) {
  const canCredit = useCanCredit();
  if (!canCredit)
    return (
      <p className="text-sm text-muted" data-testid="no-credit">
        Sent without credit: a listing can only show a GitHub user name, and Logr never shows your email address. An
        administrator reviews every suggestion first and always sees who sent it.
      </p>
    );
  return (
    <label htmlFor={id} className="flex items-start gap-2 text-sm">
      <input id={id} type="checkbox" className="mt-1" checked={credit} onChange={(e) => setCredit(e.target.checked)} />
      <span>
        Credit me: show my GitHub user name on the listing once it&apos;s approved
        <span className="block text-xs text-muted">
          You can take it off again at any time. An administrator reviews every suggestion first and always sees who sent it.
        </span>
      </span>
    </label>
  );
}

/** Take your name off one of your suggestions (and its public listing). */
function WithdrawCredit({ id, onDone }: { id: number; onDone: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  return (
    <span className="inline-flex items-center gap-2">
      <button
        type="button"
        className="btn-ghost btn-sm"
        disabled={busy}
        onClick={async () => {
          setBusy(true);
          setError(null);
          try {
            await contributions.withdrawCredit(id);
            onDone();
          } catch (e) {
            setError(e);
          } finally {
            setBusy(false);
          }
        }}
      >
        Remove my name
      </button>
      {error ? <span className="text-xs text-warm">{problem(error)}</span> : null}
    </span>
  );
}

/** The signed-in user's suggestions, newest first, with their status. */
export function MySuggestions({ tz, now, reloadKey }: { tz: string; now: Date; reloadKey: number }) {
  const [items, setItems] = useState<Suggestion[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const load = useCallback(async () => {
    try {
      setItems((await contributions.mine()).suggestions);
      setError(null);
    } catch (e) {
      setError(e);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load, reloadKey]);

  if (error) return <ErrorState error={error} onRetry={load} />;
  if (!items) return <Skeleton className="h-16 w-full rounded-xl" />;
  if (!items.length) return <p className="text-sm text-muted">You haven&apos;t suggested any hackathons yet.</p>;
  return (
    <ul className="card divide-y divide-line" aria-label="Your suggestions">
      {items.map((s) => (
        <li key={s.id} className="flex flex-wrap items-start justify-between gap-x-4 gap-y-1 px-5 py-3 text-sm">
          <div className="min-w-0">
            <p className="font-medium">
              {s.uid && s.status === "approved" ? (
                <Link href={`/hackathon/?uid=${encodeURIComponent(s.uid)}`} className="link">
                  {s.listing.title}
                </Link>
              ) : (
                s.listing.title
              )}
            </p>
            <p className="text-xs text-muted" title={formatShort(s.created_at, tz, now)}>
              Suggested {relative(s.created_at, now)}
              {s.reviewed_at && ` · reviewed ${relative(s.reviewed_at, now)}`}
              {s.credit ? " · credited to you" : " · without credit"}
            </p>
            {s.reason && <p className="mt-1 text-xs text-ink">Reason: {s.reason}</p>}
          </div>
          <div className="flex items-center gap-2">
            {s.credit && <WithdrawCredit id={s.id} onDone={load} />}
            <SuggestionStatusChip status={s.status} />
          </div>
        </li>
      ))}
    </ul>
  );
}

/** On a hackathon you added by hand: edit it, delete it, or suggest it for everyone. */
export function OwnerPanel({ h, tz, onChanged }: { h: ListingOut; tz: string; onChanged: () => void }) {
  const router = useRouter();
  const [editing, setEditing] = useState(false);
  const [credit, setCredit] = useState(false);
  const [suggested, setSuggested] = useState<Suggestion | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const canCredit = useCanCredit();

  const remove = async () => {
    if (!window.confirm(`Delete “${h.title}”? Your tracking of it, its notes and to-dos go too.`)) return;
    setBusy(true);
    setError(null);
    try {
      await contributions.remove(h.uid);
      router.push("/add/");
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };
  const suggest = async () => {
    setBusy(true);
    setError(null);
    try {
      setSuggested(await contributions.suggest({ uid: h.uid, credit: credit && canCredit }));
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="card mt-6 px-5 py-5" aria-labelledby="owner-h">
      <h2 id="owner-h" className="text-sm font-semibold">
        You added this hackathon
      </h2>
      <p className="mt-1 text-sm text-muted">Only you can see it. It gets reminders and calendar entries once you track it.</p>
      {editing ? (
        <div className="mt-4">
          <ListingForm
            initial={listingIn(h)}
            tz={tz}
            idPrefix="edit"
            submitLabel="Save changes"
            onCancel={() => setEditing(false)}
            onSubmit={async (l) => {
              await contributions.edit(h.uid, l);
              setEditing(false);
              onChanged();
            }}
          />
        </div>
      ) : (
        <div className="mt-4 flex flex-wrap gap-2">
          <button type="button" className="btn-secondary btn-sm" onClick={() => setEditing(true)}>
            Edit
          </button>
          <button type="button" className="btn-ghost btn-sm text-warm" disabled={busy} onClick={remove}>
            Delete
          </button>
        </div>
      )}
      <div className="mt-5 border-t border-line pt-4">
        <h3 className="text-sm font-medium">Suggest for everyone</h3>
        {suggested ? (
          <p className="mt-1 text-sm text-good" role="status">
            Sent for review. Your copy stays private; see{" "}
            <Link href="/add/" className="link">
              your suggestions
            </Link>{" "}
            for the decision.
          </p>
        ) : (
          <>
            <p className="mt-1 text-sm text-muted">An administrator reviews it; once approved, a copy joins the public list.</p>
            <div className="mt-3">
              <CreditChoice credit={credit} setCredit={setCredit} id="owner-credit" />
            </div>
            <button type="button" className="btn-secondary btn-sm mt-3" disabled={busy} onClick={suggest}>
              Suggest for everyone
            </button>
          </>
        )}
      </div>
      {error ? (
        <p role="alert" className="mt-2 text-sm text-warm">
          {problem(error)}
        </p>
      ) : null}
    </section>
  );
}

/** Admins, on a community listing: take it off the public list. */
export function TakeDown({ uid }: { uid: string }) {
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [error, setError] = useState<unknown>(null);
  if (!open)
    return (
      <button type="button" className="btn-ghost btn-sm text-warm" onClick={() => setOpen(true)}>
        Take down
      </button>
    );
  return (
    <form
      className="flex flex-wrap items-center gap-2"
      onSubmit={async (e) => {
        e.preventDefault();
        try {
          await contributions.takeDown(uid, reason.trim());
          router.push("/admin/suggestions/");
        } catch (e2) {
          setError(e2);
        }
      }}
    >
      <label htmlFor="takedown-reason" className="sr-only">
        Why (the suggester sees it)
      </label>
      <input id="takedown-reason" className="field py-1.5" maxLength={500} placeholder="Why (the suggester sees it)" value={reason} onChange={(e) => setReason(e.target.value)} />
      <button type="submit" className="btn-secondary btn-sm text-warm">
        Take it down
      </button>
      {error ? <span className="text-xs text-warm">{problem(error)}</span> : null}
    </form>
  );
}
