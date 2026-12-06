"use client";

import Link from "next/link";
import { Suspense, useCallback, useEffect, useState } from "react";
import { LLMPanel } from "@/components/LLMPanel";
import { SyncPanel } from "@/components/SyncPanel";
import { ErrorState, InlineError, PageHeader, PageSection, Skeleton, cx, useDocTitle } from "@/components/ui";
import { api, type AdminUser, type Invite, type InviteCreated } from "@/lib/api";
import { useNow, useSession } from "@/lib/session";
import { formatShort, relative } from "@/lib/time";

function Users() {
  const { me, tz } = useSession();
  const now = useNow();
  const [users, setUsers] = useState<AdminUser[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [actionError, setActionError] = useState<unknown>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setUsers((await api.adminUsers()).users);
      setError(null);
    } catch (e) {
      setError(e);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  const toggle = async (u: AdminUser) => {
    const disable = !u.disabled_at;
    if (disable && !window.confirm(`Disable ${u.login}? They're signed out everywhere and can't sign in until enabled again. Their data is kept.`))
      return;
    setBusy(u.id);
    setActionError(null);
    try {
      await api.setUserDisabled(u.id, disable);
      await load();
    } catch (e) {
      setActionError(e);
    } finally {
      setBusy(null);
    }
  };

  return (
    <PageSection id="users-h" title="Users" subtitle="Everyone with an account on this server.">
      <InlineError error={actionError} />
      {error ? (
        <ErrorState error={error} onRetry={load} />
      ) : !users ? (
        <Skeleton className="h-32 w-full rounded-xl" />
      ) : users.length === 0 ? (
        <div className="card px-5 py-8 text-center text-sm text-muted">No accounts yet.</div>
      ) : (
        <div className="card overflow-x-auto">
          <table className="w-full min-w-[44rem] text-left text-sm">
            <thead className="border-b border-line bg-sunken/60 text-xs text-faint">
              <tr>
                <th scope="col" className="px-5 py-2.5 font-medium">User</th>
                <th scope="col" className="px-3 py-2.5 font-medium">Joined</th>
                <th scope="col" className="px-3 py-2.5 font-medium">Last sign-in</th>
                <th scope="col" className="px-3 py-2.5 text-right font-medium">Tracked</th>
                <th scope="col" className="px-3 py-2.5 text-right font-medium">Sessions</th>
                <th scope="col" className="px-5 py-2.5 text-right font-medium">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {users.map((u) => (
                <tr key={u.id} className={cx(u.disabled_at && "text-muted")}>
                  <th scope="row" className="px-5 py-3 font-normal">
                    <span className="font-medium">{u.name}</span>{" "}
                    <span className="text-xs text-muted">
                      @{u.login} · {u.id}
                    </span>
                    {u.is_admin && <span className="ml-2 rounded bg-accent-soft px-1.5 py-0.5 text-xs text-accent">Admin</span>}
                    {u.disabled_at && <span className="ml-2 rounded bg-warm-soft px-1.5 py-0.5 text-xs text-warm">Disabled</span>}
                  </th>
                  <td className="px-3 py-3 tabular-nums" title={formatShort(u.created_at, tz, now)}>
                    {relative(u.created_at, now)}
                  </td>
                  <td className="px-3 py-3 tabular-nums">{u.last_login_at ? relative(u.last_login_at, now) : "—"}</td>
                  <td className="px-3 py-3 text-right tabular-nums">{u.tracked}</td>
                  <td className="px-3 py-3 text-right tabular-nums">{u.sessions}</td>
                  <td className="px-5 py-3 text-right">
                    {!u.is_admin && u.id !== me?.user?.id && (
                      <button type="button" className="btn-ghost btn-sm" disabled={busy !== null} onClick={() => toggle(u)}>
                        {u.disabled_at ? "Enable" : "Disable"}
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </PageSection>
  );
}

function NewInvite({ onCreated }: { onCreated: () => void }) {
  const [note, setNote] = useState("");
  const [days, setDays] = useState(14);
  const [made, setMade] = useState<InviteCreated | null>(null);
  const [copied, setCopied] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);

  const create = async () => {
    setBusy(true);
    setError(null);
    setCopied(false);
    try {
      setMade(await api.createInvite(note.trim(), days));
      setNote("");
      onCreated();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="px-5 py-5">
      <form
        className="flex flex-wrap items-end gap-3"
        onSubmit={(e) => {
          e.preventDefault();
          void create();
        }}
      >
        <div className="min-w-[14rem] flex-1">
          <label htmlFor="invite-note" className="text-xs text-muted">
            Who it&apos;s for (only admins see this)
          </label>
          <input id="invite-note" className="field mt-1 w-full" maxLength={200} value={note} onChange={(e) => setNote(e.target.value)} placeholder="Ada, design team" />
        </div>
        <div>
          <label htmlFor="invite-days" className="text-xs text-muted">
            Valid for
          </label>
          <select id="invite-days" className="field mt-1" value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {[1, 3, 7, 14, 30, 90].map((d) => (
              <option key={d} value={d}>
                {d === 1 ? "1 day" : `${d} days`}
              </option>
            ))}
          </select>
        </div>
        <button type="submit" className="btn-primary" disabled={busy}>
          Create invite link
        </button>
      </form>
      <InlineError error={error} />
      {made && (
        <div className="mt-4 rounded-lg border border-line bg-sunken/60 p-4" role="status">
          <p className="text-sm font-medium">Send this link. It works once, and it won&apos;t be shown again.</p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <input className="field flex-1 font-mono text-xs" readOnly value={made.url} onFocus={(e) => e.currentTarget.select()} aria-label="Invite link" />
            <button
              type="button"
              className="btn-secondary btn-sm"
              onClick={async () => {
                try {
                  await navigator.clipboard.writeText(made.url);
                  setCopied(true);
                } catch {
                  setCopied(false);
                }
              }}
            >
              {copied ? "Copied" : "Copy"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function Invites() {
  const { me, tz } = useSession();
  const now = useNow();
  const [invites, setInvites] = useState<Invite[] | null>(null);
  const [error, setError] = useState<unknown>(null);

  const load = useCallback(async () => {
    try {
      setInvites((await api.invites()).invites);
      setError(null);
    } catch (e) {
      setError(e);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  const remove = async (id: number) => {
    try {
      await api.deleteInvite(id);
      await load();
    } catch (e) {
      setError(e);
    }
  };

  const policy = me?.signup;
  return (
    <PageSection
      id="invites-h"
      title="Invites"
      subtitle={
        policy === "invite"
          ? "New accounts need an invite link. Admins and existing users can always sign in."
          : `Sign-up is “${policy}” on this server (LOGR_SIGNUP), so invite links aren't needed for now.`
      }
      className="mt-10"
    >
      <div className="card divide-y divide-line">
        <NewInvite onCreated={load} />
        {error ? (
          <div className="px-5 py-4">
            <ErrorState error={error} onRetry={load} />
          </div>
        ) : !invites ? (
          <div className="px-5 py-4">
            <Skeleton className="h-10 w-full" />
          </div>
        ) : invites.length === 0 ? (
          <p className="px-5 py-4 text-sm text-muted">No invites yet.</p>
        ) : (
          <ul className="divide-y divide-line">
            {invites.map((i) => (
              <li key={i.id} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-5 py-3 text-sm">
                <span className="min-w-0 flex-1">
                  <span className="font-medium">{i.note || `Invite #${i.id}`}</span>{" "}
                  <span
                    className={cx(
                      "ml-1 rounded px-1.5 py-0.5 text-xs",
                      i.status === "open" ? "bg-good-soft text-good" : i.status === "used" ? "bg-sunken text-muted" : "bg-warm-soft text-warm",
                    )}
                  >
                    {i.status}
                  </span>
                  <span className="block text-xs text-muted">
                    {i.status === "used" && i.used_at
                      ? `Used by ${i.used_by} ${relative(i.used_at, now)}`
                      : i.expires_at
                        ? `${i.status === "expired" ? "Expired" : "Expires"} ${formatShort(i.expires_at, tz, now)}`
                        : "No expiry"}
                    {" · "}created by {i.created_by}
                  </span>
                </span>
                {i.status !== "used" && (
                  <button type="button" className="btn-ghost btn-sm" onClick={() => remove(i.id)}>
                    Delete
                  </button>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>
    </PageSection>
  );
}

function Admin() {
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
        title="Admin"
        subtitle="Accounts, invites and the data sync on this server."
        actions={
          <Link href="/admin/suggestions/" className="btn-secondary">
            Review suggestions
          </Link>
        }
      />
      {me.auth_mode === "oauth" ? (
        <>
          <Users />
          <Invites />
        </>
      ) : (
        <div className="card px-5 py-6 text-sm text-muted">
          Single-user mode (LOGR_AUTH=local) has no accounts or invites. Run with LOGR_AUTH=oauth to share this server.
        </div>
      )}
      <SyncPanel />
      <LLMPanel />
    </>
  );
}

export default function Page() {
  useDocTitle("Admin");
  return (
    <Suspense fallback={null}>
      <Admin />
    </Suspense>
  );
}
