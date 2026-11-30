"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { api, type ListingOut, type Recommendations } from "@/lib/api";
import { HackathonRow } from "./HackathonRow";
import { IconChevronDown } from "./icons";
import { cx } from "./ui";

const KEY = "logr.recommended.open";

/** "Recommended for you" on Discover: a few open hackathons that fit the user,
 * each with the reasons it was picked. */
export function Recommended({ tz, now }: { tz: string; now: Date }) {
  const [data, setData] = useState<Recommendations | null>(null);
  const [open, setOpen] = useState(true);

  useEffect(() => {
    try {
      if (localStorage.getItem(KEY) === "0") setOpen(false);
    } catch {
      /* storage unavailable: keep it open */
    }
    api.recommendations(4).then(setData, () => setData(null));
  }, []);

  if (!data || data.items.length === 0) return null;

  const toggle = () => {
    setOpen((o) => {
      try {
        localStorage.setItem(KEY, o ? "0" : "1");
      } catch {
        /* ignore */
      }
      return !o;
    });
  };
  const onTracked = (uid: string, s: ListingOut["tracked_status"]) =>
    setData((d) => d && { ...d, items: d.items.map((it) => (it.listing.uid === uid ? { ...it, listing: { ...it.listing, tracked_status: s } } : it)) });

  return (
    <section aria-labelledby="rec-h" className="mt-6">
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
        <h2 id="rec-h" className="text-sm font-semibold text-ink">
          <button type="button" className="inline-flex items-center gap-1.5 rounded-md" aria-expanded={open} onClick={toggle}>
            <IconChevronDown width={16} height={16} className={cx("transition-transform", !open && "-rotate-90")} />
            Recommended for you
          </button>
        </h2>
        <p className="text-xs text-muted">
          {data.needs_skills ? (
            <>
              <Link href="/settings/" className="link">
                Add your skills
              </Link>{" "}
              for better picks
            </>
          ) : (
            <>Based on {data.skills.length ? `your skills (${data.skills.slice(0, 3).join(", ")})` : "what you track"}</>
          )}
        </p>
      </div>
      {open && (
        <ul className="card divide-y divide-line overflow-hidden">
          {data.items.map((it) => (
            <li key={it.listing.uid}>
              <HackathonRow as="div" h={it.listing} tz={tz} now={now} onTracked={onTracked} />
              {it.reasons.length > 0 && (
                <p className="-mt-2 px-4 pb-3 text-xs text-muted sm:px-5">
                  <span className="font-medium text-accent">Why: </span>
                  {it.reasons.join(" · ")}
                </p>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
