"use client";

import { useCallback, useEffect, useState } from "react";
import { api, type SessionInfo } from "@/lib/api";
import { clearOfflineData } from "@/lib/offline";
import { useNow, useSession } from "@/lib/session";
import { formatShort, relative } from "@/lib/time";
import { InlineError, PageSection, Skeleton } from "./ui";

/** "Firefox on macOS" from a user-agent string; falls back to the raw text. */
export function describeAgent(ua: string | null): string {
  if (!ua) return "Unknown browser";
  const browser = /Edg\//.test(ua)
    ? "Edge"
    : /Firefox\//.test(ua)
      ? "Firefox"
      : /Chrome\//.test(ua)
        ? "Chrome"
        : /Safari\//.test(ua)
          ? "Safari"
          : null;
  const os = /iPhone|iPad/.test(ua)
    ? "iOS"
    : /Android/.test(ua)
      ? "Android"
      : /Mac OS X|Macintosh/.test(ua)
        ? "macOS"
        : /Windows/.test(ua)
          ? "Windows"
          : /Linux/.test(ua)
            ? "Linux"
            : null;
  if (browser && os) return `${browser} on ${os}`;
  return browser || os || ua.slice(0, 60);
}

function Sessions() {
  const { tz } = useSession();
  const now = useNow();
  const [sessions, setSessions] = useState<SessionInfo[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState<number | "all" | null>(null);

  const load = useCallback(async () => {
    try {
      setSessions((await api.sessions()).sessions);
      setError(null);
    } catch (e) {
      setError(e);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  const end = async (id: number) => {
    setBusy(id);
    try {
      await api.endSession(id);
      await load();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  };
  const endAll = async () => {
    if (!window.confirm("Sign out of Logr on every device, including this one?")) return;
    setBusy("all");
    try {
      await api.logoutEverywhere();
      await clearOfflineData();
      window.location.href = "/";
    } catch (e) {
      setError(e);
      setBusy(null);
    }
  };

  return (
    <div className="px-5 py-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="text-sm font-medium">Where you&apos;re signed in</h3>
          <p className="mt-0.5 text-xs text-muted">Sessions end after 14 days without use, and after 90 days in any case.</p>
        </div>
        <button type="button" className="btn-secondary btn-sm" disabled={busy !== null} onClick={endAll}>
          Sign out everywhere
        </button>
      </div>
      <InlineError error={error} />
      {!sessions ? (
        <Skeleton className="mt-4 h-16 w-full" />
      ) : (
        <ul className="mt-4 divide-y divide-line rounded-lg border border-line">
          {sessions.map((s) => (
            <li key={s.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-3 text-sm">
              <span className="min-w-0 flex-1">
                <span className="font-medium">{describeAgent(s.user_agent)}</span>
                {s.current && <span className="ml-2 rounded bg-accent-soft px-1.5 py-0.5 text-xs text-accent">This browser</span>}
                <span className="block text-xs text-muted" title={s.user_agent ?? undefined}>
                  Signed in {formatShort(s.created_at, tz, now)} · active {relative(s.last_seen_at, now)}
                </span>
              </span>
              {!s.current && (
                <button type="button" className="btn-ghost btn-sm" disabled={busy !== null} onClick={() => end(s.id)}>
                  Sign out
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function DeleteAccount({ login }: { login: string }) {
  const [open, setOpen] = useState(false);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  const remove = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.deleteAccount();
      await clearOfflineData();
      window.location.href = "/";
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };

  if (!open)
    return (
      <button type="button" className="btn-secondary btn-sm text-warm" onClick={() => setOpen(true)}>
        Delete account…
      </button>
    );
  return (
    <form
      className="mt-3 rounded-lg border border-warm/30 bg-warm-soft p-4"
      onSubmit={(e) => {
        e.preventDefault();
        if (typed === login) void remove();
      }}
    >
      <p className="text-sm">
        This deletes your account and everything Logr keeps for it: tracked hackathons, notes, teams, to-dos, saved
        searches, preferences, notification settings and your calendar feed. It can&apos;t be undone. Download your data
        first if you want a copy.
      </p>
      <label htmlFor="confirm-login" className="mt-3 block text-xs text-muted">
        Type <span className="font-mono text-ink">{login}</span> to confirm
      </label>
      <div className="mt-1 flex flex-wrap items-center gap-2">
        <input
          id="confirm-login"
          className="field max-w-xs"
          autoComplete="off"
          value={typed}
          onChange={(e) => setTyped(e.target.value)}
        />
        <button type="submit" className="btn-primary" disabled={busy || typed !== login}>
          Delete my account
        </button>
        <button type="button" className="btn-ghost" onClick={() => setOpen(false)}>
          Cancel
        </button>
      </div>
      <InlineError error={error} />
    </form>
  );
}

export function AccountSettings({ className }: { className?: string }) {
  const { me } = useSession();
  if (!me?.user) return null;
  const oauth = me.auth_mode === "oauth";
  return (
    <PageSection id="account-h" title="Account" subtitle="Your sessions and your data." className={className}>
      <div className="card divide-y divide-line">
        {oauth && <Sessions />}
        <div className="px-5 py-5">
          <h3 className="text-sm font-medium">Your data</h3>
          <p className="mt-0.5 text-xs text-muted">
            A JSON file of everything you&apos;ve added: tracked hackathons with notes, teams and to-dos, saved searches and
            preferences.{oauth ? "" : " The logr CLI can import it (`logr import`)."}
          </p>
          <div className="mt-3 flex flex-wrap items-center gap-2">
            <a className="btn-secondary btn-sm" href={api.exportUrl} download>
              Download your data
            </a>
            {oauth && <DeleteAccount login={me.user.login} />}
          </div>
        </div>
      </div>
    </PageSection>
  );
}
