"use client";

// Phase 9.2: your workspaces (/workspace/) and one workspace's members,
// invites and activity (/workspace/?id=N).

import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useState, type FormEvent } from "react";
import { Avatar, BoardActivity } from "@/components/Workspaces";
import { EmptyState, ErrorState, InlineError, PageHeader, RequireUser, SectionTitle, Skeleton, cx, useDocTitle } from "@/components/ui";
import { ApiError, workspacesApi, type Member, type MemberRole, type Workspace, type WsInvite, type WsInviteCreated } from "@/lib/api";
import { useSession } from "@/lib/session";
import { formatShort } from "@/lib/time";
import { memberName, useWorkspace } from "@/lib/workspace";

function useBusy() {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  const run = async (fn: () => Promise<unknown>): Promise<boolean> => {
    setBusy(true);
    setErr(null);
    try {
      await fn();
      return true;
    } catch (e) {
      setErr(e);
      return false;
    } finally {
      setBusy(false);
    }
  };
  return { busy, err, run };
}

// --- /workspace/: the list -----------------------------------------------------------------

function WorkspaceList() {
  const ws = useWorkspace();
  const { busy, err, run } = useBusy();
  const [name, setName] = useState("");
  const router = useRouter();
  if (!ws.list) return <Skeleton className="h-40 w-full" />;
  if (!ws.enabled)
    return (
      <EmptyState title="Workspaces are off on this server">
        Shared workspaces need a Logr server with accounts. The operator can turn them on with LOGR_WORKSPACES=on.
      </EmptyState>
    );
  const create = async (e: FormEvent) => {
    e.preventDefault();
    let made: Workspace | null = null;
    if (await run(async () => (made = await workspacesApi.create(name.trim())))) {
      await ws.reload();
      if (made) router.push(`/workspace/?id=${(made as Workspace).id}`);
    }
  };
  return (
    <>
      <PageHeader title="Workspaces" subtitle="Shared boards: track hackathons with your team, with roles for who may change what." />
      {ws.list.length > 0 && (
        <ul className="card mb-8 divide-y divide-line">
          {ws.list.map((w) => (
            <li key={w.id} className="flex flex-wrap items-center gap-3 px-4 py-3">
              <Link href={`/workspace/?id=${w.id}`} className="font-medium hover:underline">
                {w.name}
              </Link>
              <span className="text-xs text-muted">
                {w.role} · {w.members} member{w.members === 1 ? "" : "s"}
              </span>
              <button type="button" className="btn-secondary btn-sm ml-auto" onClick={() => ws.select(w.id)}>
                {ws.current?.id === w.id ? "Showing its board" : "Show its board"}
              </button>
            </li>
          ))}
        </ul>
      )}
      <SectionTitle>New workspace</SectionTitle>
      <form onSubmit={create} className="flex max-w-lg flex-wrap items-start gap-2">
        <label htmlFor="ws-name" className="sr-only">
          Workspace name
        </label>
        <input id="ws-name" className="field flex-1" maxLength={80} placeholder="e.g. Night Owls" value={name} onChange={(e) => setName(e.target.value)} />
        <button type="submit" className="btn-primary" disabled={busy || !name.trim()}>
          Create
        </button>
        <div className="basis-full">
          <InlineError error={err} />
        </div>
      </form>
    </>
  );
}

// --- /workspace/?id=N: members, invites, activity -----------------------------------------------

function InviteForm({ id, onMade }: { id: number; onMade: () => void }) {
  const { tz } = useSession();
  const { busy, err, run } = useBusy();
  const [role, setRole] = useState<MemberRole>("editor");
  const [multi, setMulti] = useState(false);
  const [email, setEmail] = useState("");
  const [made, setMade] = useState<WsInviteCreated | null>(null);
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setMade(null);
    let out: WsInviteCreated | null = null;
    const body = { role, max_uses: multi ? null : 1, ...(email.trim() ? { email: email.trim() } : {}) };
    if (await run(async () => (out = await workspacesApi.invite(id, body)))) {
      setMade(out);
      setEmail("");
      onMade();
    }
  };
  return (
    <form onSubmit={submit} className="space-y-3">
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <label className="flex items-center gap-2">
          Joins as
          <select className="field w-auto py-1" value={role} onChange={(e) => setRole(e.target.value as MemberRole)}>
            <option value="editor">editor (changes status, notes, to-dos)</option>
            <option value="viewer">viewer (reads only)</option>
          </select>
        </label>
        <label className="flex items-center gap-2">
          <input type="checkbox" checked={multi} onChange={(e) => setMulti(e.target.checked)} />
          anyone with the link (not just one person)
        </label>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor="ws-invite-email" className="sr-only">
          Email address (optional)
        </label>
        <input
          id="ws-invite-email"
          type="email"
          className="field max-w-xs"
          placeholder="Email it to (optional)"
          value={email}
          onChange={(e) => setEmail(e.target.value)}
        />
        <button type="submit" className="btn-primary" disabled={busy}>
          {email.trim() ? "Send invite" : "Make invite link"}
        </button>
      </div>
      <InlineError error={err} />
      {made && (
        <div className="rounded-lg border border-accent/30 bg-accent-soft px-4 py-3 text-sm" role="status">
          <p className="mb-1 font-medium">{made.emailed ? `Sent to ${made.invite.email}. The link, shown only now:` : "The link, shown only now:"}</p>
          <input readOnly aria-label="Invite link" data-testid="invite-link" className="field font-mono text-xs" value={made.url} onFocus={(e) => e.target.select()} />
          <p className="mt-1 text-xs text-muted">
            It works until {formatShort(made.invite.expires_at, tz)}
            {made.invite.max_uses === 1 ? ", for one person" : ""}. Share it privately.
          </p>
        </div>
      )}
    </form>
  );
}

function Invites({ id, version }: { id: number; version: number }) {
  const { tz } = useSession();
  const [list, setList] = useState<WsInvite[] | null>(null);
  const { err, run } = useBusy();
  const load = useCallback(() => run(async () => setList((await workspacesApi.invites(id)).invites)), [id]); // eslint-disable-line react-hooks/exhaustive-deps
  useEffect(() => {
    void load();
  }, [load, version]);
  const open = (list ?? []).filter((i) => i.status === "open");
  return (
    <>
      <InlineError error={err} />
      {open.length > 0 && (
        <ul className="mt-4 divide-y divide-line rounded-lg border border-line text-sm">
          {open.map((i) => (
            <li key={i.id} className="flex flex-wrap items-center gap-2 px-3 py-2">
              <span>
                {i.role}, {i.max_uses === null ? "anyone with the link" : "one person"}
                {i.email ? ` · sent to ${i.email}` : ""}
              </span>
              <span className="text-xs text-faint">until {formatShort(i.expires_at, tz)}</span>
              <button type="button" className="btn-ghost btn-sm ml-auto text-warm" onClick={() => run(async () => {
                await workspacesApi.revokeInvite(id, i.id);
                await load();
              })}>
                Revoke
              </button>
            </li>
          ))}
        </ul>
      )}
    </>
  );
}

function MemberRow({ w, m, me, onChange }: { w: Workspace; m: Member; me: string; onChange: () => Promise<void> }) {
  const { busy, err, run } = useBusy();
  const owner = w.role === "owner";
  const self = m.user_id === me;
  return (
    <li className="flex flex-wrap items-center gap-3 px-4 py-3" data-testid="member">
      <Avatar m={m} size={28} />
      <div className="min-w-0">
        <p className="truncate text-sm font-medium">
          {memberName(m)}
          {self && <span className="ml-1 text-xs text-faint">(you)</span>}
        </p>
        {m.login && m.name && <p className="truncate text-xs text-muted">@{m.login}</p>}
      </div>
      <div className="ml-auto flex flex-wrap items-center gap-2">
        {owner && !self && m.role !== "owner" ? (
          <>
            <label className="sr-only" htmlFor={`role-${m.user_id}`}>
              Role of {memberName(m)}
            </label>
            <select
              id={`role-${m.user_id}`}
              className="field w-auto py-1 text-sm"
              value={m.role}
              disabled={busy}
              onChange={(e) => run(async () => {
                await workspacesApi.setRole(w.id, m.user_id, e.target.value as MemberRole);
                await onChange();
              })}
            >
              <option value="editor">editor</option>
              <option value="viewer">viewer</option>
            </select>
            <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => {
              if (!window.confirm(`Make ${memberName(m)} the owner? You become an editor.`)) return;
              void run(async () => {
                await workspacesApi.transfer(w.id, m.user_id);
                await onChange();
              });
            }}>
              Make owner
            </button>
            <button type="button" className="btn-ghost btn-sm text-warm" disabled={busy} onClick={() => {
              if (!window.confirm(`Remove ${memberName(m)}? They lose access at once.`)) return;
              void run(async () => {
                await workspacesApi.removeMember(w.id, m.user_id);
                await onChange();
              });
            }}>
              Remove
            </button>
          </>
        ) : (
          <span className="text-xs text-muted">{m.role}</span>
        )}
      </div>
      {err ? (
        <div className="basis-full">
          <InlineError error={err} />
        </div>
      ) : null}
    </li>
  );
}

function WorkspaceDetail({ id }: { id: number }) {
  const { me, tz } = useSession();
  const ws = useWorkspace();
  const router = useRouter();
  const [w, setW] = useState<Workspace | null>(null);
  const [members, setMembers] = useState<Member[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [version, setVersion] = useState(0);
  const [name, setName] = useState("");
  const { busy, err, run } = useBusy();
  useDocTitle(w?.name ?? "Workspace");

  const load = useCallback(async () => {
    try {
      const [ww, mm] = await Promise.all([workspacesApi.get(id), workspacesApi.members(id)]);
      setW(ww);
      setName(ww.name);
      setMembers(mm.members);
      setError(null);
    } catch (e) {
      setError(e);
    }
  }, [id]);
  useEffect(() => {
    void load();
  }, [load]);

  if (error) {
    if (error instanceof ApiError && error.status === 404)
      return (
        <EmptyState title="No such workspace" action={<Link href="/workspace/" className="btn-secondary">Your workspaces</Link>}>
          It doesn&apos;t exist, or you&apos;re not a member.
        </EmptyState>
      );
    return <ErrorState error={error} onRetry={load} />;
  }
  if (!w || !members || !me?.user) return <Skeleton className="h-60 w-full" />;
  const owner = w.role === "owner";
  const gone = async () => {
    if (ws.current?.id === w.id) ws.select(null);
    await ws.reload();
    router.push("/workspace/");
  };

  return (
    <>
      <PageHeader
        title={w.name}
        subtitle={`You're ${w.role === "owner" ? "the owner" : `an ${w.role}`} · ${w.members} member${w.members === 1 ? "" : "s"}`}
        actions={
          <button type="button" className="btn-secondary" onClick={() => {
            ws.select(w.id);
            router.push("/mine/");
          }}>
            Open its board
          </button>
        }
      />
      <InlineError error={err} />

      <SectionTitle>Members</SectionTitle>
      <ul className="card mb-8 divide-y divide-line">
        {members.map((m) => (
          <MemberRow key={m.user_id} w={w} m={m} me={me.user!.id} onChange={async () => {
            await load();
            await ws.reload();
          }} />
        ))}
      </ul>

      {owner && (
        <section className="mb-8">
          <SectionTitle>Invite people</SectionTitle>
          <div className="card px-5 py-4">
            <InviteForm id={w.id} onMade={() => setVersion((v) => v + 1)} />
            <Invites id={w.id} version={version} />
          </div>
        </section>
      )}

      <SectionTitle>Activity</SectionTitle>
      <div className="card mb-8">
        <BoardActivity tz={tz} workspaceId={w.id} members={members} limit={50} />
      </div>

      <SectionTitle>Settings</SectionTitle>
      <div className="card space-y-4 px-5 py-4">
        {owner && (
          <form className="flex max-w-lg flex-wrap gap-2" onSubmit={async (e) => {
            e.preventDefault();
            if (await run(() => workspacesApi.rename(w.id, name.trim()))) {
              await load();
              await ws.reload();
            }
          }}>
            <label htmlFor="ws-rename" className="sr-only">
              Name
            </label>
            <input id="ws-rename" className="field flex-1" maxLength={80} value={name} onChange={(e) => setName(e.target.value)} />
            <button type="submit" className="btn-secondary" disabled={busy || !name.trim() || name.trim() === w.name}>
              Rename
            </button>
          </form>
        )}
        <div className="flex flex-wrap gap-2">
          {!owner && (
            <button type="button" className={cx("btn-secondary")} disabled={busy} onClick={async () => {
              if (!window.confirm(`Leave “${w.name}”? You lose access to its board.`)) return;
              if (await run(() => workspacesApi.leave(w.id))) await gone();
            }}>
              Leave workspace
            </button>
          )}
          {owner && (
            <button type="button" className="btn-secondary text-warm" disabled={busy} onClick={async () => {
              if (!window.confirm(`Delete “${w.name}” with everything on its board? This can't be undone.`)) return;
              if (await run(() => workspacesApi.remove(w.id))) await gone();
            }}>
              Delete workspace
            </button>
          )}
          {owner && <p className="basis-full text-xs text-muted">To leave, make someone else the owner first.</p>}
        </div>
      </div>
    </>
  );
}

function Inner() {
  const sp = useSearchParams();
  const id = Number(sp.get("id"));
  useDocTitle("Workspaces");
  return Number.isInteger(id) && id > 0 ? <WorkspaceDetail key={id} id={id} /> : <WorkspaceList />;
}

export default function Page() {
  return (
    <Suspense fallback={null}>
      <RequireUser what="use shared workspaces">
        <Inner />
      </RequireUser>
    </Suspense>
  );
}
