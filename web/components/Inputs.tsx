"use client";

// Phase 10.2: personal access tokens (for the "Save to Logr" browser extension)
// and the address to forward announcement emails to.

import { useCallback, useEffect, useState } from "react";
import { inputsApi, type ApiToken, type Mailbox } from "@/lib/api";
import { useNow, useSession } from "@/lib/session";
import { formatShort, relative } from "@/lib/time";
import { InlineError, PageSection, Skeleton } from "./ui";

const EXPIRY: { label: string; days: number | null }[] = [
  { label: "30 days", days: 30 },
  { label: "90 days", days: 90 },
  { label: "1 year", days: 365 },
  { label: "Never", days: null },
];

function Tokens() {
  const { tz } = useSession();
  const now = useNow();
  const [tokens, setTokens] = useState<ApiToken[] | null>(null);
  const [name, setName] = useState("");
  const [days, setDays] = useState<number | null>(90);
  const [created, setCreated] = useState<string | null>(null);
  const [busy, setBusy] = useState<number | "new" | null>(null);
  const [error, setError] = useState<unknown>(null);

  const load = useCallback(async () => {
    try {
      setTokens((await inputsApi.tokens()).tokens);
      setError(null);
    } catch (e) {
      setError(e);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  const create = async () => {
    setBusy("new");
    setError(null);
    try {
      const made = await inputsApi.createToken(name.trim(), days);
      setCreated(made.token);
      setName("");
      await load();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  };
  const revoke = async (t: ApiToken) => {
    if (!window.confirm(`Revoke “${t.name}”? Anything using it stops working at once.`)) return;
    setBusy(t.id);
    try {
      await inputsApi.revokeToken(t.id);
      await load();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="px-5 py-5">
      <h3 className="text-sm font-medium">Access tokens</h3>
      <p className="mt-0.5 text-xs text-muted">
        For the “Save to Logr” browser extension or your own scripts. A token can only send text or a page to Logr and read the drafts it
        makes; it can&apos;t change your settings, see your tracked hackathons or delete anything.
      </p>
      <form
        className="mt-3 flex flex-wrap items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          if (name.trim()) void create();
        }}
      >
        <label htmlFor="token-name" className="sr-only">
          Token name
        </label>
        <input
          id="token-name"
          className="field max-w-xs flex-1"
          placeholder="e.g. Chrome on my laptop"
          maxLength={60}
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
        <label htmlFor="token-expiry" className="sr-only">
          Expires after
        </label>
        <select
          id="token-expiry"
          className="field w-auto"
          value={days === null ? "" : String(days)}
          onChange={(e) => setDays(e.target.value ? Number(e.target.value) : null)}
        >
          {EXPIRY.map((x) => (
            <option key={x.label} value={x.days === null ? "" : String(x.days)}>
              Expires: {x.label}
            </option>
          ))}
        </select>
        <button type="submit" className="btn-secondary" disabled={busy !== null || !name.trim()}>
          Create token
        </button>
      </form>
      {created && (
        <div role="status" className="mt-3 rounded-lg border border-line bg-sunken/40 p-3">
          <label htmlFor="token-new" className="text-xs font-medium">
            Your new token. Copy it now: Logr won&apos;t show it again.
          </label>
          <input
            id="token-new"
            className="field mt-1 w-full font-mono text-xs"
            readOnly
            value={created}
            spellCheck={false}
            onFocus={(e) => e.currentTarget.select()}
          />
          <button type="button" className="btn-ghost btn-sm mt-1" onClick={() => setCreated(null)}>
            Done
          </button>
        </div>
      )}
      <InlineError error={error} />
      {!tokens ? (
        <Skeleton className="mt-4 h-12 w-full" />
      ) : tokens.length === 0 ? (
        <p className="mt-3 text-xs text-faint">No tokens yet.</p>
      ) : (
        <ul className="mt-4 divide-y divide-line rounded-lg border border-line" aria-label="Your access tokens">
          {tokens.map((t) => (
            <li key={t.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-3 text-sm">
              <span className="min-w-0 flex-1">
                <span className="font-medium">{t.name}</span> <span className="font-mono text-xs text-muted">{t.prefix}…</span>
                {t.expired && <span className="ml-2 rounded bg-warm-soft px-1.5 py-0.5 text-xs text-warm">Expired</span>}
                <span className="block text-xs text-muted">
                  Created {formatShort(t.created_at, tz, now)} · {t.last_used_at ? `used ${relative(t.last_used_at, now)}` : "never used"}
                  {" · "}
                  {t.expires_at ? `${t.expired ? "expired" : "expires"} ${formatShort(t.expires_at, tz, now)}` : "no expiry"}
                </span>
              </span>
              <button type="button" className="btn-ghost btn-sm" disabled={busy !== null} onClick={() => revoke(t)}>
                Revoke
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function Forwarding() {
  const [box, setBox] = useState<Mailbox | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  useEffect(() => {
    inputsApi.mailbox().then(setBox, setError);
  }, []);

  const act = async (fn: () => Promise<Mailbox | void>, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusy(true);
    setError(null);
    try {
      await fn();
      setBox(await inputsApi.mailbox());
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  if (!box) return error ? <div className="px-5 py-5"><InlineError error={error} /></div> : null;
  if (!box.available) return null; // this server doesn't read forwarded email
  return (
    <div className="px-5 py-5">
      <h3 className="text-sm font-medium">Forward emails to Logr</h3>
      <p className="mt-0.5 text-xs text-muted">
        Forward a hackathon announcement to your private address and Logr makes a draft for you to check. Logr only accepts mail from your
        confirmed email addresses
        {box.senders.length ? ` (${box.senders.join(", ")})` : ": confirm one under Notifications first"}. The email itself isn&apos;t kept.
      </p>
      {box.address ? (
        <>
          <label htmlFor="forward-address" className="sr-only">
            Your forwarding address
          </label>
          <input
            id="forward-address"
            className="field mt-3 w-full max-w-md font-mono text-xs sm:text-sm"
            readOnly
            value={box.address}
            spellCheck={false}
            onFocus={(e) => e.currentTarget.select()}
          />
          <div className="mt-2 flex flex-wrap gap-2">
            <button
              type="button"
              className="btn-secondary btn-sm"
              disabled={busy}
              onClick={() => act(inputsApi.mailboxRotate, "Make a new address? The current one stops working at once.")}
            >
              New address
            </button>
            <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => act(inputsApi.mailboxOff)}>
              Turn off
            </button>
          </div>
        </>
      ) : (
        <button type="button" className="btn-secondary mt-3" disabled={busy} onClick={() => act(inputsApi.mailboxOn)}>
          Get my forwarding address
        </button>
      )}
      <InlineError error={error} />
    </div>
  );
}

export function InputsSettings({ className }: { className?: string }) {
  const { me } = useSession();
  if (!me?.user) return null;
  return (
    <PageSection
      id="inputs-h"
      title="Sending hackathons to Logr"
      subtitle="The browser extension and forwarded email. What they send becomes a draft; nothing is saved until you check it."
      className={className}
    >
      <div className="card divide-y divide-line">
        <Tokens />
        <Forwarding />
      </div>
    </PageSection>
  );
}
