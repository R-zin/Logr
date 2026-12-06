"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { InlineError, PageHeader, useDocTitle } from "@/components/ui";
import { api } from "@/lib/api";

/** Where the link in a confirmation email lands. Confirming takes a click (a
 * POST), so mail scanners that open links don't confirm on the user's behalf. */
export default function ConfirmEmailPage() {
  useDocTitle("Confirm your email");
  const [token, setToken] = useState<string | null | undefined>(undefined);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [address, setAddress] = useState<string | null>(null);

  useEffect(() => {
    const url = new URL(window.location.href);
    setToken(url.searchParams.get("token"));
    if (url.searchParams.has("token")) {
      url.searchParams.delete("token");
      window.history.replaceState(null, "", url.pathname + url.search + url.hash);
    }
  }, []);

  const confirm = async () => {
    if (!token) return;
    setBusy(true);
    setError(null);
    try {
      setAddress((await api.confirmEmail(token)).address);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mx-auto max-w-xl">
      <PageHeader title="Confirm your email" subtitle="Logr sends deadline reminders only to addresses their owner has confirmed." />
      <div className="card p-5" aria-live="polite">
        {address ? (
          <>
            <p className="text-sm">
              Confirmed: reminders will go to <span className="font-medium">{address}</span>.
            </p>
            <Link href="/settings" className="btn-secondary mt-4 inline-flex">
              Notification settings
            </Link>
          </>
        ) : token === undefined ? null : !token ? (
          <p className="text-sm text-muted">This page needs the link from the confirmation email. Send a new one from Settings.</p>
        ) : (
          <>
            <p className="text-sm">Press Confirm to start getting Logr reminders at the address this link was sent to.</p>
            <p className="mt-1 text-xs text-muted">If you didn&apos;t ask for this, close the page: nothing will be sent.</p>
            <button type="button" className="btn-primary mt-4" onClick={confirm} disabled={busy}>
              {busy ? "Confirming…" : "Confirm"}
            </button>
            <InlineError error={error} />
          </>
        )}
      </div>
    </div>
  );
}
