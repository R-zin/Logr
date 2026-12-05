"use client";

// Phase 9.2: the pieces of shared workspaces that sit inside other pages: the
// board switcher in the navigation, member avatars, "Move to workspace…", a
// to-do's assignee, notes with their authors, and a board's activity log.
// Each renders nothing on your own board, so pages stay as they were for
// personal use.

import Link from "next/link";
import { useCallback, useEffect, useId, useState } from "react";
import { api, workspacesApi, type Member, type TrackedOut, type ChecklistItem, type WsEvent } from "@/lib/api";
import { useSession } from "@/lib/session";
import { statusLabel } from "@/lib/labels";
import { formatDateTime, relative } from "@/lib/time";
import { memberName, useWorkspace } from "@/lib/workspace";
import { InlineError, cx } from "./ui";

// --- the switcher --------------------------------------------------------------------

export function WorkspaceSwitcher() {
  const ws = useWorkspace();
  const id = useId();
  if (!ws.enabled || !ws.list) return null;
  return (
    <div className="flex items-center gap-1.5">
      <label htmlFor={id} className="sr-only">
        Board
      </label>
      <select
        id={id}
        data-testid="workspace-switcher"
        value={ws.current?.id ?? ""}
        onChange={(e) => ws.select(e.target.value ? Number(e.target.value) : null)}
        className="max-w-[11rem] cursor-pointer truncate rounded-md border border-line bg-surface py-1 pl-2 pr-7 text-sm text-ink"
      >
        <option value="">My board</option>
        {ws.list.map((w) => (
          <option key={w.id} value={w.id}>
            {w.name}
          </option>
        ))}
      </select>
      <Link
        href={ws.current ? `/workspace/?id=${ws.current.id}` : "/workspace/"}
        className="hidden rounded-md px-2 py-1 text-sm text-muted hover:text-ink sm:inline"
      >
        {ws.current ? "Members" : "Workspaces"}
      </Link>
    </div>
  );
}

// --- avatars -------------------------------------------------------------------------

export function Avatar({ m, size = 20 }: { m: Member | undefined; size?: number }) {
  const name = memberName(m);
  if (m?.avatar_url)
    return (
      // eslint-disable-next-line @next/next/no-img-element
      <img src={m.avatar_url} alt={name} title={name} width={size} height={size} className="rounded-full border border-line bg-sunken" style={{ width: size, height: size }} />
    );
  return (
    <span
      title={name}
      aria-label={name}
      className="inline-flex items-center justify-center rounded-full border border-line bg-accent-soft font-semibold text-accent"
      style={{ width: size, height: size, fontSize: Math.round(size * 0.5) }}
    >
      {(m?.name || m?.login || "?").slice(0, 1).toUpperCase()}
    </span>
  );
}

/** Who is on a card of a workspace's board: whoever has an open to-do on it or wrote a note. */
export function CardPeople({ t }: { t: TrackedOut }) {
  const ws = useWorkspace();
  if (!ws.current || !t.workspace_id) return null;
  const ids: string[] = [];
  for (const c of t.checklist) if (!c.done && c.assignee_id && !ids.includes(c.assignee_id)) ids.push(c.assignee_id);
  for (const n of t.note_entries ?? []) if (n.author_id && !ids.includes(n.author_id)) ids.push(n.author_id);
  const people = ids.map((id) => ws.member(id)).filter((m): m is Member => !!m);
  if (!people.length) return null;
  return (
    <span className="flex -space-x-1.5" aria-label={`On it: ${people.map((m) => memberName(m)).join(", ")}`}>
      {people.slice(0, 4).map((m) => (
        <Avatar key={m.user_id} m={m} size={18} />
      ))}
      {people.length > 4 && <span className="pl-2 text-[11px] text-faint">+{people.length - 4}</span>}
    </span>
  );
}

// --- moving a hackathon onto a workspace's board -------------------------------------------

/** On your own board: a menu of the workspaces you may edit. */
export function MoveToWorkspace({ uid, title, onMoved }: { uid: string; title: string; onMoved: () => void }) {
  const ws = useWorkspace();
  const id = useId();
  const [err, setErr] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const targets = (ws.list ?? []).filter((w) => w.role !== "viewer");
  if (!ws.enabled || ws.current || !targets.length) return null;
  return (
    <span className="inline-flex flex-col">
      <label htmlFor={id} className="sr-only">
        Move {title} to a workspace
      </label>
      <select
        id={id}
        value=""
        disabled={busy}
        onChange={async (e) => {
          const target = Number(e.target.value);
          if (!target) return;
          const name = targets.find((w) => w.id === target)?.name ?? "the workspace";
          if (!window.confirm(`Move ${title} to “${name}”? Its status, history, notes and to-dos go with it, and its members see them.`)) return;
          setBusy(true);
          setErr(null);
          try {
            await workspacesApi.move(target, uid);
            onMoved();
          } catch (x) {
            setErr(x);
          } finally {
            setBusy(false);
          }
        }}
        className="max-w-full cursor-pointer rounded-md border border-line bg-surface py-0.5 pl-1.5 pr-6 text-[11px] text-muted hover:text-ink"
      >
        <option value="">Move to workspace…</option>
        {targets.map((w) => (
          <option key={w.id} value={w.id}>
            {w.name}
          </option>
        ))}
      </select>
      <InlineError error={err} />
    </span>
  );
}

// --- a to-do's assignee ------------------------------------------------------------------

export function TodoAssignee({ t, item, onChange }: { t: TrackedOut; item: ChecklistItem; onChange: (t: TrackedOut) => void }) {
  const ws = useWorkspace();
  const id = useId();
  const [err, setErr] = useState<unknown>(null);
  if (!ws.current || !t.workspace_id) return null;
  const who = ws.member(item.assignee_id);
  if (!ws.canEdit)
    return item.assignee_id ? <span className="mt-0.5 block text-xs text-muted">for {memberName(who)}</span> : null;
  return (
    <span className="mt-0.5 block">
      <label htmlFor={id} className="sr-only">
        Who “{item.text}” is for
      </label>
      <select
        id={id}
        value={item.assignee_id ?? ""}
        onChange={async (e) => {
          setErr(null);
          try {
            onChange(await workspacesApi.assign(t.uid, item.id, e.target.value || null));
          } catch (x) {
            setErr(x);
          }
        }}
        className="cursor-pointer rounded border-0 bg-transparent py-0 pl-0 pr-6 text-xs text-muted hover:text-ink"
      >
        <option value="">for everyone</option>
        {ws.members.map((m) => (
          <option key={m.user_id} value={m.user_id}>
            for {memberName(m)}
          </option>
        ))}
        {item.assignee_id && !who && <option value={item.assignee_id}>for a former member</option>}
      </select>
      <InlineError error={err} />
    </span>
  );
}

// --- notes with their authors ------------------------------------------------------------

/** On a workspace's board, who wrote a note (avatar and name); nothing on your
 * own board. The notes themselves, with editing, are Phase 9.4's list in
 * TrackingPanel. */
export function NoteAuthor({ t, authorId }: { t: TrackedOut; authorId: string }) {
  const ws = useWorkspace();
  if (!ws.current || !t.workspace_id) return null;
  const m = ws.member(authorId);
  return (
    <span className="flex items-center gap-1.5" data-testid="note-author">
      <Avatar m={m} size={18} />
      <span className="font-medium text-muted">{memberName(m)}</span>
      <span aria-hidden="true">·</span>
    </span>
  );
}

// --- the activity log ----------------------------------------------------------------------

function describe(e: WsEvent, name: (id: string | null) => string): string {
  switch (e.kind) {
    case "tracked":
      return "added it to the board";
    case "untracked":
      return "moved it to the trash";
    case "restored":
      return "brought it back from the trash";
    case "deleted":
      return "deleted it for good";
    case "archived":
      return "archived it";
    case "unarchived":
      return "took it out of the archive";
    case "moved_in":
      return "moved it here from their own board";
    case "status": {
      const [from, to] = (e.detail ?? "").split(">");
      return to ? `moved it from ${statusLabel(from)} to ${statusLabel(to)}` : "changed its status";
    }
    case "note":
      return "added a note";
    case "todo_done":
      return e.detail ? `completed “${e.detail}”` : "completed a to-do";
    case "joined":
      return "joined the workspace";
    case "left":
      return "left the workspace";
    case "removed":
      return `removed ${name(e.detail)}`;
    case "role":
      return `changed ${name(e.detail)}'s role`;
    case "owner":
      return `made ${name(e.detail)} the owner`;
    default:
      return e.kind;
  }
}

/** The workspace's activity, for one hackathon (``uid``) or all of it.
 * `members`: whose names to show, when the workspace isn't the board picked in
 * the switcher (its own page); otherwise the picked board's. */
export function BoardActivity({ uid, tz, workspaceId, members, limit = 20 }: { uid?: string; tz: string; workspaceId?: number; members?: Member[]; limit?: number }) {
  const ws = useWorkspace();
  const wid = workspaceId ?? ws.current?.id;
  const member = (id: string | null) => (members ? members.find((m) => m.user_id === id) : ws.member(id));
  const [events, setEvents] = useState<WsEvent[] | null>(null);
  const [err, setErr] = useState<unknown>(null);
  const load = useCallback(async () => {
    if (!wid) return;
    try {
      setEvents((await workspacesApi.events(wid, { uid, limit })).events);
    } catch (x) {
      setErr(x);
    }
  }, [wid, uid, limit]);
  useEffect(() => {
    void load();
  }, [load]);
  if (!wid) return null;
  const name = (id: string | null) => (id === "(deleted)" ? "a deleted account" : memberName(member(id), "a former member"));
  const now = new Date();
  return (
    <section aria-label="Activity" className="px-5 py-4">
      <h3 className="mb-2 text-xs font-semibold uppercase tracking-wide text-faint">Activity</h3>
      <InlineError error={err} />
      {events && events.length === 0 && <p className="text-sm text-faint">Nothing yet.</p>}
      {events && events.length > 0 && (
        <ol className="space-y-1.5" data-testid="activity">
          {events.map((e) => (
            <li key={e.id} className="flex items-start gap-2 text-sm">
              <Avatar m={member(e.actor_id)} size={18} />
              <p className="min-w-0 flex-1">
                <span className="font-medium">{name(e.actor_id)}</span> {describe(e, name)}
                {!uid && e.uid && (
                  <>
                    {" "}
                    ·{" "}
                    <Link href={`/hackathon/?uid=${encodeURIComponent(e.uid)}`} className="link">
                      {e.uid}
                    </Link>
                  </>
                )}
                <time dateTime={e.at} title={formatDateTime(e.at, tz)} className={cx("ml-1.5 text-xs text-faint")}>
                  {relative(e.at, now)}
                </time>
              </p>
            </li>
          ))}
        </ol>
      )}
    </section>
  );
}

// --- the calendar feed ---------------------------------------------------------------------

/** Settings: whether your calendar feed includes your workspaces' boards (pref `feed_workspaces`). */
export function FeedWorkspacesSetting() {
  const ws = useWorkspace();
  const { prefs, setPrefs } = useSession();
  const [err, setErr] = useState<unknown>(null);
  if (!ws.enabled || !ws.list?.length || !prefs) return null;
  const on = prefs.feed_workspaces?.value !== "no";
  return (
    <div className="mt-3 text-sm">
      <label className="flex items-center gap-2">
        <input
          type="checkbox"
          checked={on}
          onChange={async (e) => {
            setErr(null);
            try {
              const r = await api.setPref("feed_workspaces", e.target.checked ? "yes" : "no");
              setPrefs({ ...prefs, feed_workspaces: { value: r.value, description: r.description } });
            } catch (x) {
              setErr(x);
            }
          }}
        />
        Include my workspaces&apos; hackathons in my calendar feed
      </label>
      <InlineError error={err} />
    </div>
  );
}
