"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { Suspense, useCallback, useEffect, useState } from "react";
import { CreditChoice, MySuggestions, useCanCredit } from "@/components/Contributions";
import { IngestPanel } from "@/components/IngestPanel";
import { ListingForm } from "@/components/ListingForm";
import { PageHeader, PageSection, RequireUser, Skeleton, cx, useDocTitle } from "@/components/ui";
import { api, contributions, type ListingOut } from "@/lib/api";
import { useNow, useSession } from "@/lib/session";
import { formatShort } from "@/lib/time";

type Audience = "me" | "everyone";

/** Phase 8.4: add a hackathon only you see, or suggest one for everyone. */
function AddForm({ onSuggested }: { onSuggested: () => void }) {
  const router = useRouter();
  const { tz } = useSession();
  const [audience, setAudience] = useState<Audience>("me");
  const [credit, setCredit] = useState(false); // off unless asked for
  const canCredit = useCanCredit();
  const [sent, setSent] = useState<string | null>(null);
  const [formKey, setFormKey] = useState(0);

  return (
    <div className="card px-5 py-5">
      <fieldset className="mb-5">
        <legend className="text-sm font-medium">Who sees it</legend>
        <div className="mt-2 grid gap-2 sm:grid-cols-2">
          {(
            [
              ["me", "Only me", "Added to your list now, with reminders once you track it. Nobody else can see it."],
              ["everyone", "Suggest for everyone", "An administrator reviews it first; once approved it joins the public list."],
            ] as const
          ).map(([value, label, help]) => (
            <label
              key={value}
              className={cx(
                "flex cursor-pointer gap-3 rounded-lg border px-3 py-2.5 text-sm",
                audience === value ? "border-accent bg-accent-soft/50" : "border-line",
              )}
            >
              <input type="radio" name="audience" value={value} checked={audience === value} onChange={() => setAudience(value)} className="mt-1" />
              <span>
                <span className="font-medium">{label}</span>
                <span className="block text-xs text-muted">{help}</span>
              </span>
            </label>
          ))}
        </div>
      </fieldset>
      {sent && (
        <p className="mb-4 rounded-lg bg-good-soft px-4 py-2.5 text-sm text-good" role="status">
          Thanks: “{sent}” is waiting for review. Its status is below.
        </p>
      )}
      <ListingForm
        key={formKey}
        tz={tz}
        idPrefix="add"
        submitLabel={audience === "me" ? "Add hackathon" : "Send suggestion"}
        onSubmit={async (listing) => {
          if (audience === "me") {
            const h = await contributions.add(listing);
            router.push(`/hackathon/?uid=${encodeURIComponent(h.uid)}`);
            return;
          }
          await contributions.suggest({ listing, credit: credit && canCredit });
          setSent(listing.title);
          setFormKey((k) => k + 1);
          onSuggested();
        }}
      >
        {audience === "everyone" && <CreditChoice credit={credit} setCredit={setCredit} id="add-credit" />}
      </ListingForm>
    </div>
  );
}

function AddedByYou({ tz, now }: { tz: string; now: Date }) {
  const [items, setItems] = useState<ListingOut[] | null>(null);
  useEffect(() => {
    api.hackathons({ source: ["manual"], include_closed: true, no_prefs: true, limit: 200 }).then(
      (r) => setItems(r.items.filter((h) => h.owned)),
      () => setItems([]),
    );
  }, []);
  if (!items) return <Skeleton className="h-16 w-full rounded-xl" />;
  if (!items.length) return <p className="text-sm text-muted">Nothing yet. Hackathons you add for yourself show up here and in Discover.</p>;
  return (
    <ul className="card divide-y divide-line" aria-label="Hackathons you added">
      {items.map((h) => (
        <li key={h.uid} className="flex flex-wrap items-baseline justify-between gap-x-4 px-5 py-3 text-sm">
          <Link href={`/hackathon/?uid=${encodeURIComponent(h.uid)}`} className="link font-medium">
            {h.title}
          </Link>
          <span className="text-xs text-muted">
            {h.next_deadline ? `${h.next_deadline.label} ${formatShort(h.next_deadline.at, tz, now)}` : "No upcoming deadline"}
          </span>
        </li>
      ))}
    </ul>
  );
}

function Add() {
  const { tz } = useSession();
  const now = useNow();
  const [reloadKey, setReloadKey] = useState(0);
  const suggested = useCallback(() => setReloadKey((k) => k + 1), []);
  return (
    <RequireUser what="add hackathons">
      <PageHeader title="Add a hackathon" subtitle="Know of one Logr doesn't list? Add it for yourself, or suggest it for everyone." />
      <IngestPanel tz={tz} now={now} />
      <AddForm onSuggested={suggested} />
      <PageSection id="added-h" title="Added by you" subtitle="Only you see these." className="mt-10">
        <AddedByYou tz={tz} now={now} />
      </PageSection>
      <PageSection id="suggestions-h" title="Your suggestions" subtitle="What you suggested for everyone, and what the administrators decided." className="mt-10">
        <MySuggestions tz={tz} now={now} reloadKey={reloadKey} />
      </PageSection>
    </RequireUser>
  );
}

export default function Page() {
  useDocTitle("Add a hackathon");
  return (
    <Suspense fallback={null}>
      <Add />
    </Suspense>
  );
}
