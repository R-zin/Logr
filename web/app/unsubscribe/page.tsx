"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { InlineError, PageHeader, useDocTitle } from "@/components/ui";
import { api, type RouteKind } from "@/lib/api";

const WHAT: Record<RouteKind, string> = {
  reminder: "deadline reminders",
  moved: "alerts about dates that moved",
  digest: "saved-search digests",
  account: "account notices",
};

/** Phase 9.3: where the "Stop these emails" link in an email lands. Stopping
 * takes a click (a POST), so mail scanners that open links change nothing.
 * Mail programs with a one-click button POST to the API directly. No sign-in:
 * the token in the link is the proof. */
export default function UnsubscribePage() {
  useDocTitle("Stop these emails");
  const [token, setToken] = useState<string | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [done, setDone] = useState<RouteKind | null>(null);

  useEffect(() => {
    const url = new URL(window.location.href);
    setToken(url.searchParams.get("token"));
    if (url.searchParams.has("token")) {
      url.searchParams.delete("token");
      window.history.replaceState(null, "", url.pathname + url.search + url.hash);
    }
  }, []);

  const stop = async () => {
    if (!token) return;
    setBusy(true);
    setError(null);
    try {
      setDone((await api.unsubscribe(token)).kind);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mx-auto max-w-xl">
      <PageHeader title="Stop these emails" subtitle="Stop one kind of email from Logr. Your other notification channels keep working." />
      <div className="card p-5" aria-live="polite">
        {done ? (
          <>
            <p className="text-sm">
              Done: no more {WHAT[done]} by email. Your other channels, if you set any up, still get them.
            </p>
            <Link href="/settings/#notify-h" className="btn-secondary mt-4 inline-flex">
              Notification settings
            </Link>
          </>
        ) : token === undefined ? null : !token ? (
          <p className="text-sm text-muted">
            This page needs the link from an email. You can change what Logr sends in{" "}
            <Link href="/settings/#notify-h" className="link">
              Settings
            </Link>
            .
          </p>
        ) : (
          <>
            <p className="text-sm">Press Stop to get no more emails of the kind this link came with.</p>
            <button type="button" className="btn-primary mt-4" onClick={stop} disabled={busy}>
              {busy ? "Stopping…" : "Stop these emails"}
            </button>
            <InlineError error={error} />
          </>
        )}
      </div>
    </div>
  );
}
