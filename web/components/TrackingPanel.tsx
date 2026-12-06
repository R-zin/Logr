"use client";

import { useState, type FormEvent, type ReactNode } from "react";
import {
  api,
  STATUSES,
  type ChecklistItem,
  type NoteOut,
  type PayoutStatus,
  type Status,
  type TrackedDepthPatch,
  type TrackedOut,
} from "@/lib/api";
import { PAYOUT_LABEL, STATUS_LABEL, statusLabel } from "@/lib/labels";
import { dayKey, endOfDayIso, formatDate, formatDateTime, formatShort, relative, urgency } from "@/lib/time";
import { IconPlus, IconTrash, IconX } from "./icons";
import { MuteToggle } from "./MuteToggle";
import { Approx, InlineError, SectionTitle, StatusChip, cx } from "./ui";
import { BoardActivity, MoveToWorkspace, NoteAuthor, TodoAssignee } from "./Workspaces";

type Mutate = (fn: () => Promise<TrackedOut>) => Promise<boolean>;

function Block({ title, aside, children }: { title: string; aside?: ReactNode; children: ReactNode }) {
  return (
    <section className="border-t border-line px-5 py-5 first:border-t-0">
      <SectionTitle aside={aside}>{title}</SectionTitle>
      {children}
    </section>
  );
}

export function TrackingPanel({
  t,
  tz,
  now,
  onChange,
  onUntracked,
}: {
  t: TrackedOut;
  tz: string;
  now: Date;
  onChange: (t: TrackedOut) => void;
  onUntracked: () => void;
}) {
  const [err, setErr] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [statusNote, setStatusNote] = useState("");
  const [note, setNote] = useState("");
  const [mate, setMate] = useState("");
  const [repo, setRepo] = useState(t.repo_url ?? "");
  const [todo, setTodo] = useState("");
  const [due, setDue] = useState("");
  const [editingTodo, setEditingTodo] = useState<number | null>(null); // Phase 9.4

  const mutate: Mutate = async (fn) => {
    setBusy(true);
    setErr(null);
    try {
      onChange(await fn());
      return true;
    } catch (e) {
      setErr(e);
      return false;
    } finally {
      setBusy(false);
    }
  };

  const submit = (fn: () => Promise<boolean | void>) => async (e: FormEvent) => {
    e.preventDefault();
    await fn();
  };

  const open = t.checklist.filter((c) => !c.done).length;

  return (
    <div className="card overflow-hidden" aria-busy={busy}>
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line bg-sunken/60 px-5 py-4">
        <div>
          <h2 className="text-sm font-semibold">{t.workspace_id ? "The workspace's tracking" : "Your tracking"}</h2>
          <p className="text-xs text-muted">
            Tracked since {formatShort(t.added_at, tz, now)}
            {t.archived_at && <> · archived {formatShort(t.archived_at, tz, now)}</>}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1">
          <MuteToggle uid={t.uid} workspaceId={t.workspace_id ?? null} /> {/* Phase 9.3: yours, on this board */}
          <ArchiveButton t={t} busy={busy} mutate={mutate} />
          <button
            type="button"
            className="btn-ghost btn-sm text-muted hover:text-warm"
            title="Moves it to the trash, with its notes, team and to-dos; you can restore it"
            onClick={async () => {
              setBusy(true);
              try {
                await api.untrack(t.uid);
                onUntracked();
              } catch (e) {
                setErr(e);
              } finally {
                setBusy(false);
              }
            }}
          >
            Untrack
          </button>
          <MoveToWorkspace uid={t.uid} title={t.hackathon?.title ?? t.uid} onMoved={onUntracked} />
        </div>
      </div>

      {err ? (
        <div className="px-5 pt-4">
          <InlineError error={err} />
        </div>
      ) : null}

      <Block title="Status">
        <div className="flex flex-wrap items-end gap-2">
          <div className="min-w-[10rem] flex-1">
            <label htmlFor="tp-status" className="label">
              Current status
            </label>
            <select
              id="tp-status"
              className="field"
              value={t.status}
              disabled={busy}
              onChange={async (e) => {
                const status = e.target.value as Status;
                const ok = await mutate(() => api.updateTracked(t.uid, { status, status_note: statusNote.trim() || undefined }));
                if (ok) setStatusNote("");
              }}
            >
              {STATUSES.map((s) => (
                <option key={s} value={s}>
                  {STATUS_LABEL[s]}
                </option>
              ))}
            </select>
          </div>
          <div className="min-w-[10rem] flex-[2]">
            <label htmlFor="tp-status-note" className="label">
              Note for the next change <span className="font-normal text-faint">(optional)</span>
            </label>
            <input
              id="tp-status-note"
              className="field"
              value={statusNote}
              placeholder="e.g. team of 4"
              onChange={(e) => setStatusNote(e.target.value)}
            />
          </div>
        </div>
        {t.next_action && (
          <p className="mt-3 text-sm">
            <span className="text-muted">Next: </span>
            <span className="font-medium">{t.next_action.label}</span>{" "}
            <span className="text-muted">
              {t.next_action.approximate && <Approx />}
              {formatShort(t.next_action.at, tz, now)} ·{" "}
              <span className={cx(urgency(t.next_action.at, now) === "critical" && "font-semibold text-warm")}>
                {relative(t.next_action.at, now)}
              </span>
            </span>
          </p>
        )}
      </Block>

      <Block title="Checklist" aside={t.checklist.length ? <span className="text-xs text-faint">{open} open</span> : null}>
        {t.checklist.length > 0 && (
          <ul className="mb-3 space-y-1">
            {t.checklist.map((c) => {
              const u = c.due_at && !c.done ? urgency(c.due_at, now) : "later";
              if (editingTodo === c.id)
                return <TodoEditor key={c.id} uid={t.uid} item={c} tz={tz} busy={busy} mutate={mutate} onDone={() => setEditingTodo(null)} />;
              return (
                <li key={c.id} className="group flex items-start gap-3 rounded-lg px-2 py-1.5 hover:bg-sunken/60">
                  <input
                    id={`todo-${c.id}`}
                    type="checkbox"
                    className="mt-0.5 h-4 w-4 shrink-0 accent-[rgb(var(--accent))]"
                    checked={c.done}
                    disabled={busy}
                    onChange={(e) => mutate(() => api.setTodoDone(t.uid, c.id, e.target.checked))}
                  />
                  <label htmlFor={`todo-${c.id}`} className="min-w-0 flex-1 cursor-pointer text-sm">
                    <span className={cx("block break-words", c.done && "text-faint line-through")}>{c.text}</span>
                    <TodoAssignee t={t} item={c} onChange={onChange} />
                    {c.due_at && (
                      <span
                        className={cx(
                          "mt-0.5 block text-xs",
                          c.done ? "text-faint" : u === "critical" || u === "past" ? "font-medium text-warm" : u === "soon" ? "text-ink" : "text-muted",
                        )}
                      >
                        due {formatShort(c.due_at, tz, now)}
                        {!c.done && ` · ${relative(c.due_at, now)}`}
                      </span>
                    )}
                  </label>
                  <button
                    type="button"
                    className="rounded px-1 text-xs text-faint opacity-60 hover:bg-surface hover:text-ink group-hover:opacity-100 focus-visible:opacity-100"
                    onClick={() => setEditingTodo(c.id)}
                  >
                    Edit<span className="sr-only"> “{c.text}”</span>
                  </button>
                  <button
                    type="button"
                    className="rounded p-1 text-faint opacity-60 hover:bg-surface hover:text-warm group-hover:opacity-100 focus-visible:opacity-100"
                    onClick={() => mutate(() => api.deleteTodo(t.uid, c.id))}
                  >
                    <IconTrash width={14} height={14} />
                    <span className="sr-only">Delete “{c.text}”</span>
                  </button>
                </li>
              );
            })}
          </ul>
        )}
        <form
          className="flex flex-wrap gap-2"
          onSubmit={submit(async () => {
            if (!todo.trim()) return;
            const dueIso = due ? endOfDayIso(due, tz) : null;
            if (await mutate(() => api.addTodo(t.uid, todo.trim(), dueIso))) {
              setTodo("");
              setDue("");
            }
          })}
        >
          <label htmlFor="tp-todo" className="sr-only">
            New to-do
          </label>
          <input id="tp-todo" className="field min-w-[12rem] flex-[3]" placeholder="Add a to-do" value={todo} onChange={(e) => setTodo(e.target.value)} />
          <label htmlFor="tp-due" className="sr-only">
            Due date (23:59 in {tz})
          </label>
          <input
            id="tp-due"
            type="date"
            className="field w-auto min-w-[9rem] flex-1"
            value={due}
            onChange={(e) => setDue(e.target.value)}
            title={`Due at 23:59 ${tz}`}
          />
          <button type="submit" className="btn-secondary" disabled={busy || !todo.trim()}>
            <IconPlus width={14} height={14} /> Add
          </button>
        </form>
      </Block>

      <Block title="Team">
        <ul className="mb-3 flex flex-wrap gap-1.5">
          {t.team.length === 0 && <li className="text-sm text-faint">Just you so far.</li>}
          {t.team.map((name) => (
            <li key={name} className="inline-flex items-center gap-1 rounded-full border border-line bg-sunken py-0.5 pl-2.5 pr-1 text-sm">
              {name}
              <button
                type="button"
                className="rounded-full p-0.5 text-faint hover:bg-surface hover:text-warm"
                onClick={() => mutate(() => api.removeTeammate(t.uid, name))}
              >
                <IconX width={12} height={12} />
                <span className="sr-only">Remove {name}</span>
              </button>
            </li>
          ))}
        </ul>
        <form
          className="flex gap-2"
          onSubmit={submit(async () => {
            if (mate.trim() && (await mutate(() => api.addTeammate(t.uid, mate.trim())))) setMate("");
          })}
        >
          <label htmlFor="tp-mate" className="sr-only">
            Teammate name
          </label>
          <input id="tp-mate" className="field" placeholder="Add a teammate" value={mate} onChange={(e) => setMate(e.target.value)} />
          <button type="submit" className="btn-secondary" disabled={busy || !mate.trim()}>
            Add
          </button>
        </form>
      </Block>

      <Block title="Project repo">
        <form
          className="flex flex-wrap gap-2"
          onSubmit={submit(() => mutate(() => api.updateTracked(t.uid, { repo_url: repo.trim() || null })))}
        >
          <label htmlFor="tp-repo" className="sr-only">
            Repository URL
          </label>
          <input
            id="tp-repo"
            type="url"
            className="field min-w-0 flex-1"
            placeholder="https://github.com/you/project"
            value={repo}
            onChange={(e) => setRepo(e.target.value)}
          />
          <button type="submit" className="btn-secondary" disabled={busy || repo.trim() === (t.repo_url ?? "")}>
            Save
          </button>
          {t.repo_url && (
            <button
              type="button"
              className="btn-ghost"
              onClick={async () => {
                if (await mutate(() => api.updateTracked(t.uid, { repo_url: null }))) setRepo("");
              }}
            >
              Clear
            </button>
          )}
        </form>
        {t.repo_url && (
          <a href={t.repo_url} target="_blank" rel="noreferrer" className="link mt-2 inline-block break-all text-sm">
            {t.repo_url}
          </a>
        )}
      </Block>

      {/* Phase 9.4: submission links and the outcome */}
      <LinksBlock t={t} busy={busy} mutate={mutate} />
      <OutcomeBlock t={t} tz={tz} busy={busy} mutate={mutate} />

      <Block title="Notes">
        {/* each note once, as it was written (several lines stay one note); Phase 9.4 */}
        <NotesList t={t} tz={tz} busy={busy} mutate={mutate} />
        <form
          className="space-y-2"
          onSubmit={submit(async () => {
            if (note.trim() && (await mutate(() => api.addNote(t.uid, note.trim())))) setNote("");
          })}
        >
          <label htmlFor="tp-note" className="sr-only">
            New note
          </label>
          <textarea
            id="tp-note"
            rows={2}
            className="field resize-y"
            placeholder="Add a note (timestamped)"
            value={note}
            onChange={(e) => setNote(e.target.value)}
          />
          <button type="submit" className="btn-secondary btn-sm" disabled={busy || !note.trim()}>
            Add note
          </button>
        </form>
      </Block>

      <Block title="Status history">
        <ol className="relative space-y-3 border-l border-line pl-4">
          {[...t.history].reverse().map((h, i) => (
            <li key={i} className="relative text-sm">
              <span aria-hidden className="absolute -left-[21px] top-1.5 h-2 w-2 rounded-full border-2 border-surface bg-line ring-1 ring-line" />
              <div className="flex flex-wrap items-center gap-1.5">
                {h.old ? (
                  <>
                    <span className="text-muted">{statusLabel(h.old)}</span>
                    <span aria-label="to" className="text-faint">
                      →
                    </span>
                  </>
                ) : (
                  <span className="text-muted">Started tracking as</span>
                )}
                <StatusChip status={h.new} />
              </div>
              <time dateTime={h.changed_at} className="text-xs text-faint">
                {formatDateTime(h.changed_at, tz)}
              </time>
              {h.note && <p className="mt-0.5 text-muted">“{h.note}”</p>}
            </li>
          ))}
        </ol>
      </Block>
      {t.workspace_id ? <BoardActivity uid={t.uid} tz={tz} /> : null}
    </div>
  );
}

// --- Phase 9.4: archive, submission links, the outcome, editing notes and to-dos -----------------

function ArchiveButton({ t, busy, mutate }: { t: TrackedOut; busy: boolean; mutate: Mutate }) {
  const archived = !!t.archived_at;
  return (
    <button
      type="button"
      className="btn-ghost btn-sm text-muted hover:text-ink"
      disabled={busy}
      title={archived ? "Back to your active hackathons" : "Out of your active list, reminders and calendar feed; nothing is deleted"}
      onClick={() => mutate(() => api.updateDepth(t.uid, { archived: !archived }))}
    >
      {archived ? "Unarchive" : "Archive"}
    </button>
  );
}

/** Each note once, its lines kept together; edit or delete the ones you may (`can_edit`). */
function NotesList({ t, tz, busy, mutate }: { t: TrackedOut; tz: string; busy: boolean; mutate: Mutate }) {
  const [editing, setEditing] = useState<number | null>(null);
  const [draft, setDraft] = useState("");
  const notes: NoteOut[] = t.note_entries ?? [];
  if (notes.length === 0) return null;
  return (
    <ol className="mb-3 space-y-2.5" data-testid="notes">
      {notes.map((n) => (
        <li key={n.id} className="group text-sm">
          <div className="flex items-center gap-2 text-xs text-faint">
            <NoteAuthor t={t} authorId={n.author_id} /> {/* Phase 9.2: who wrote it, on a workspace's board */}
            <time dateTime={n.created_at}>{formatDateTime(n.created_at, tz)}</time>
            {n.edited_at && <span title={`Edited ${formatDateTime(n.edited_at, tz)}`}>(edited)</span>}
            {n.can_edit && editing !== n.id && (
              <span className="ml-auto flex gap-1 opacity-60 focus-within:opacity-100 group-hover:opacity-100">
                <button
                  type="button"
                  className="rounded px-1 hover:text-ink"
                  onClick={() => {
                    setEditing(n.id);
                    setDraft(n.text);
                  }}
                >
                  Edit<span className="sr-only"> note</span>
                </button>
                <button type="button" className="rounded px-1 hover:text-warm" disabled={busy} onClick={() => mutate(() => api.deleteNote(t.uid, n.id))}>
                  Delete<span className="sr-only"> note</span>
                </button>
              </span>
            )}
          </div>
          {editing === n.id ? (
            <form
              className="mt-1 space-y-2"
              onSubmit={async (e) => {
                e.preventDefault();
                if (draft.trim() && (await mutate(() => api.editNote(t.uid, n.id, draft.trim())))) setEditing(null);
              }}
            >
              <label htmlFor={`note-edit-${n.id}`} className="sr-only">
                Edit note
              </label>
              <textarea id={`note-edit-${n.id}`} rows={3} className="field resize-y" value={draft} onChange={(e) => setDraft(e.target.value)} />
              <div className="flex gap-2">
                <button type="submit" className="btn-secondary btn-sm" disabled={busy || !draft.trim() || draft.trim() === n.text}>
                  Save
                </button>
                <button type="button" className="btn-ghost btn-sm" onClick={() => setEditing(null)}>
                  Cancel
                </button>
              </div>
            </form>
          ) : (
            <p className="whitespace-pre-wrap break-words">{n.text}</p>
          )}
        </li>
      ))}
    </ol>
  );
}

function TodoEditor({
  uid,
  item,
  tz,
  busy,
  mutate,
  onDone,
}: {
  uid: string;
  item: ChecklistItem;
  tz: string;
  busy: boolean;
  mutate: Mutate;
  onDone: () => void;
}) {
  const [text, setText] = useState(item.text);
  const initialDue = item.due_at ? dayKey(item.due_at, tz) : "";
  const [due, setDue] = useState(initialDue);
  return (
    <li className="rounded-lg bg-sunken/60 px-2 py-2" data-testid="todo-edit">
      <form
        className="flex flex-wrap gap-2"
        onSubmit={async (e) => {
          e.preventDefault();
          if (!text.trim()) return;
          // the date only if it changed: a due time set elsewhere stays as it was
          const body = due === initialDue ? { text: text.trim() } : { text: text.trim(), due_at: due ? endOfDayIso(due, tz) : null };
          if (await mutate(() => api.editTodo(uid, item.id, body))) onDone();
        }}
      >
        <label htmlFor={`todo-edit-${item.id}`} className="sr-only">
          To-do text
        </label>
        <input id={`todo-edit-${item.id}`} className="field min-w-[12rem] flex-[3]" value={text} onChange={(e) => setText(e.target.value)} />
        <label htmlFor={`todo-edit-due-${item.id}`} className="sr-only">
          Due date (23:59 in {tz}); empty for none
        </label>
        <input
          id={`todo-edit-due-${item.id}`}
          type="date"
          className="field w-auto min-w-[9rem] flex-1"
          value={due}
          onChange={(e) => setDue(e.target.value)}
        />
        <button type="submit" className="btn-secondary btn-sm" disabled={busy || !text.trim()}>
          Save
        </button>
        <button type="button" className="btn-ghost btn-sm" onClick={onDone}>
          Cancel
        </button>
      </form>
    </li>
  );
}

const LINKS = [
  ["demo_url", "Demo", "https://youtu.be/…"],
  ["deck_url", "Slide deck", "https://docs.google.com/presentation/…"],
  ["submission_url", "Submission", "https://devpost.com/software/…"],
] as const;
type LinkKey = (typeof LINKS)[number][0];

function LinksBlock({ t, busy, mutate }: { t: TrackedOut; busy: boolean; mutate: Mutate }) {
  const [vals, setVals] = useState<Record<LinkKey, string>>({
    demo_url: t.demo_url ?? "",
    deck_url: t.deck_url ?? "",
    submission_url: t.submission_url ?? "",
  });
  const changed = LINKS.some(([k]) => vals[k].trim() !== (t[k] ?? ""));
  return (
    <Block title="Submission links">
      <form
        className="space-y-2"
        onSubmit={async (e) => {
          e.preventDefault();
          const body: TrackedDepthPatch = {};
          for (const [k] of LINKS) if (vals[k].trim() !== (t[k] ?? "")) body[k] = vals[k].trim() || null;
          await mutate(() => api.updateDepth(t.uid, body));
        }}
      >
        {LINKS.map(([k, label, placeholder]) => {
          const saved = t[k];
          return (
            <div key={k}>
              <label htmlFor={`tp-${k}`} className="label">
                {label}
              </label>
              <div className="flex gap-2">
                <input
                  id={`tp-${k}`}
                  type="url"
                  className="field min-w-0 flex-1"
                  placeholder={placeholder}
                  value={vals[k]}
                  onChange={(e) => setVals((v) => ({ ...v, [k]: e.target.value }))}
                />
                {saved && (
                  <a href={saved} target="_blank" rel="noreferrer" className="btn-ghost btn-sm self-center">
                    Open<span className="sr-only"> {label.toLowerCase()}</span>
                  </a>
                )}
              </div>
            </div>
          );
        })}
        <div className="flex items-center gap-3">
          <button type="submit" className="btn-secondary btn-sm" disabled={busy || !changed}>
            Save links
          </button>
          <span className="text-xs text-faint">https:// links only; empty a field to remove it.</span>
        </div>
      </form>
    </Block>
  );
}

function OutcomeBlock({ t, tz, busy, mutate }: { t: TrackedOut; tz: string; busy: boolean; mutate: Mutate }) {
  const initialResults = t.results_at ? dayKey(t.results_at, tz) : "";
  const [placement, setPlacement] = useState(t.placement ?? "");
  const [prize, setPrize] = useState(t.prize_won ?? "");
  const [payout, setPayout] = useState<PayoutStatus | "">(t.payout_status ?? "");
  const [results, setResults] = useState(initialResults);
  const changed =
    placement.trim() !== (t.placement ?? "") ||
    prize.trim() !== (t.prize_won ?? "") ||
    payout !== (t.payout_status ?? "") ||
    results !== initialResults;
  return (
    <Block title="Outcome">
      <form
        className="space-y-3"
        onSubmit={async (e) => {
          e.preventDefault();
          const body: TrackedDepthPatch = { placement: placement.trim() || null, prize_won: prize.trim() || null, payout_status: payout || null };
          if (results !== initialResults) body.results_at = results ? endOfDayIso(results, tz) : null;
          await mutate(() => api.updateDepth(t.uid, body));
        }}
      >
        <div className="grid gap-2 sm:grid-cols-2">
          <div>
            <label htmlFor="tp-placement" className="label">
              Placement
            </label>
            <input id="tp-placement" className="field" placeholder="e.g. 2nd place, Best use of AI" value={placement} onChange={(e) => setPlacement(e.target.value)} />
          </div>
          <div>
            <label htmlFor="tp-prize" className="label">
              Prize won
            </label>
            <input id="tp-prize" className="field" placeholder="e.g. $500" value={prize} onChange={(e) => setPrize(e.target.value)} />
          </div>
          <div>
            <label htmlFor="tp-payout" className="label">
              Prize received?
            </label>
            <select id="tp-payout" className="field" value={payout} onChange={(e) => setPayout(e.target.value as PayoutStatus | "")}>
              <option value="">—</option>
              <option value="pending">{PAYOUT_LABEL.pending}</option>
              <option value="paid">{PAYOUT_LABEL.paid}</option>
            </select>
          </div>
          <div>
            <label htmlFor="tp-results" className="label">
              Results came out
            </label>
            <input id="tp-results" type="date" className="field" value={results} onChange={(e) => setResults(e.target.value)} />
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <button type="submit" className="btn-secondary btn-sm" disabled={busy || !changed}>
            Save outcome
          </button>
          {t.payout_status === "pending" && t.results_at && (
            <span className="text-xs text-faint">
              Results {formatDate(t.results_at, tz)}: if the prize still isn&apos;t received 30 days later, you get one reminder.
            </span>
          )}
        </div>
      </form>
    </Block>
  );
}
