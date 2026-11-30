"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { IconAlert, IconCheck } from "@/components/icons";
import { EmptyState, ErrorState, InlineError, PageHeader, PageSection, RequireUser, Skeleton, SourceBadges, cx, useDocTitle } from "@/components/ui";
import {
  api,
  ApiError,
  DATE_FIELDS,
  MODES,
  type DateField,
  type ExtractStatus,
  type ImportEdits,
  type ImportOut,
  type Mode,
} from "@/lib/api";
import { MODE_LABEL, fieldLabel } from "@/lib/labels";
import { useNow, useSession } from "@/lib/session";
import { formatShort, isoToLocalInput, localInputToIso, relative } from "@/lib/time";

type Tab = "paste" | "link" | "manual";

function isLinkedIn(url: string): boolean {
  try {
    const h = new URL(url).hostname.toLowerCase();
    return h === "linkedin.com" || h.endsWith(".linkedin.com") || h === "lnkd.in";
  } catch {
    return false;
  }
}

// --- step 1: what to read ------------------------------------------------------------

function AddForm({ status, onCreated }: { status: ExtractStatus | null; onCreated: (imp: ImportOut) => void }) {
  const sp = useSearchParams();
  const { tz } = useSession();
  const presetUrl = sp.get("url") ?? "";
  const presetText = sp.get("text") ?? "";
  const [tab, setTab] = useState<Tab>(presetText || isLinkedIn(presetUrl) || !presetUrl ? "paste" : "link");
  const [text, setText] = useState(presetText);
  const [url, setUrl] = useState(presetUrl);
  const [title, setTitle] = useState("");
  const [deadline, setDeadline] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<unknown>(null);
  const aiOff = status !== null && !status.available;
  const limitHit = status !== null && status.used_last_hour >= status.hourly_limit;

  useEffect(() => {
    if (aiOff && tab !== "manual") setTab("manual");
  }, [aiOff, tab]);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setErr(null);
    try {
      let imp: ImportOut;
      if (tab === "manual") {
        const iso = deadline ? localInputToIso(deadline, tz) : null;
        imp = await api.createManualImport({ title: title.trim(), url: url.trim() || undefined, deadline: iso ?? undefined });
      } else if (tab === "paste") {
        imp = await api.createImport({ text, url: url.trim() || undefined });
      } else {
        imp = await api.createImport({ url: url.trim() });
      }
      onCreated(imp);
      setText("");
      setTitle("");
      setDeadline("");
      if (tab !== "paste") setUrl("");
    } catch (e2) {
      setErr(e2);
    } finally {
      setBusy(false);
    }
  };

  const tabs: { id: Tab; label: string }[] = [
    { id: "paste", label: "Paste a post" },
    { id: "link", label: "From a link" },
    { id: "manual", label: "Type it in" },
  ];
  const linkedInLink = tab === "link" && isLinkedIn(url);

  return (
    <div className="card">
      <div role="tablist" aria-label="How to add" className="flex gap-1 border-b border-line px-3 pt-3">
        {tabs.map((t) => {
          const disabled = aiOff && t.id !== "manual";
          return (
            <button
              key={t.id}
              role="tab"
              type="button"
              id={`tab-${t.id}`}
              aria-selected={tab === t.id}
              aria-controls="add-panel"
              disabled={disabled}
              title={disabled ? "Needs the AI reader, which isn't set up on this server" : undefined}
              onClick={() => setTab(t.id)}
              className={cx(
                "-mb-px rounded-t-md border-b-2 px-3 py-2 text-sm font-medium",
                tab === t.id ? "border-accent text-ink" : "border-transparent text-muted hover:text-ink",
                disabled && "cursor-not-allowed opacity-50",
              )}
            >
              {t.label}
            </button>
          );
        })}
      </div>
      <form id="add-panel" role="tabpanel" aria-labelledby={`tab-${tab}`} onSubmit={submit} className="space-y-4 p-5">
        {aiOff && (
          <p className="flex gap-2 rounded-lg bg-warm-soft px-3 py-2 text-sm text-ink">
            <IconAlert width={16} height={16} className="mt-0.5 shrink-0 text-warm" />
            <span>
              Reading posts automatically isn&apos;t available: {status?.reason}. You can still add a hackathon by typing it in.
            </span>
          </p>
        )}
        {tab === "paste" && (
          <>
            <div>
              <label htmlFor="add-text" className="label">
                The post or announcement
              </label>
              <textarea
                id="add-text"
                className="field mt-1 min-h-[11rem] font-[inherit]"
                placeholder={"Paste the whole post, e.g. from LinkedIn: open the post, select its text, copy, paste here."}
                value={text}
                onChange={(e) => setText(e.target.value)}
                required
              />
            </div>
            <div>
              <label htmlFor="add-url" className="label">
                Link to it <span className="font-normal text-faint">(optional, kept with the hackathon)</span>
              </label>
              <input id="add-url" type="url" className="field mt-1" placeholder="https://www.linkedin.com/posts/…" value={url} onChange={(e) => setUrl(e.target.value)} />
            </div>
          </>
        )}
        {tab === "link" && (
          <div>
            <label htmlFor="add-link" className="label">
              Page with the hackathon&apos;s details
            </label>
            <input id="add-link" type="url" required className="field mt-1" placeholder="https://club.example.edu/hackathon" value={url} onChange={(e) => setUrl(e.target.value)} />
            {linkedInLink ? (
              <p className="mt-1.5 text-xs text-warm">
                LinkedIn pages need a sign-in and its terms don&apos;t allow fetching them. Use{" "}
                <button type="button" className="link" onClick={() => setTab("paste")}>
                  Paste a post
                </button>{" "}
                instead; the link is kept.
              </p>
            ) : (
              <p className="mt-1.5 text-xs text-faint">Logr fetches this one page once. Pages built only with JavaScript can&apos;t be read; paste their text instead.</p>
            )}
          </div>
        )}
        {tab === "manual" && (
          <div className="grid gap-4 sm:grid-cols-2">
            <div className="sm:col-span-2">
              <label htmlFor="m-title" className="label">
                Name
              </label>
              <input id="m-title" required className="field mt-1" value={title} onChange={(e) => setTitle(e.target.value)} />
            </div>
            <div className="sm:col-span-2">
              <label htmlFor="m-url" className="label">
                Link
              </label>
              <input id="m-url" type="url" className="field mt-1" placeholder="https://…" value={url} onChange={(e) => setUrl(e.target.value)} />
            </div>
            <div>
              <label htmlFor="m-deadline" className="label">
                Registration closes <span className="font-normal text-faint">({tz.replace(/_/g, " ")})</span>
              </label>
              <input id="m-deadline" type="datetime-local" className="field mt-1" value={deadline} onChange={(e) => setDeadline(e.target.value)} />
            </div>
          </div>
        )}
        <div className="flex flex-wrap items-center gap-3">
          <button
            type="submit"
            className="btn-primary"
            disabled={busy || linkedInLink || (tab !== "manual" && limitHit) || (tab === "paste" ? !text.trim() : tab === "link" ? !url.trim() : !title.trim())}
          >
            {busy ? (tab === "manual" ? "Adding…" : "Reading…") : tab === "manual" ? "Review" : "Read it"}
          </button>
          {busy && tab !== "manual" && <span className="text-xs text-muted">This takes a few seconds.</span>}
          {tab !== "manual" && status && !aiOff && (
            <span className={cx("text-xs", limitHit ? "text-warm" : "text-faint")}>
              {limitHit
                ? `You've used all ${status.hourly_limit} reads this hour.`
                : `Read by AI; you review everything before it's saved.`}
            </span>
          )}
        </div>
        <InlineError error={err} />
      </form>
    </div>
  );
}

// --- step 2: review --------------------------------------------------------------------

function ConfidenceChip({ c }: { c: ImportOut["confidence"] }) {
  const cls = c === "high" ? "bg-good-soft text-good" : c === "medium" ? "bg-accent-soft text-accent" : "bg-warm-soft text-warm";
  return <span className={cx("rounded-full px-2 py-0.5 text-xs font-medium", cls)}>{c} confidence</span>;
}

function ReviewCard({ imp, onDone }: { imp: ImportOut; onDone: (imp: ImportOut, savedUid: string | null) => void }) {
  const { tz } = useSession();
  const now = useNow();
  const c = imp.candidate;
  const [title, setTitle] = useState(c.title);
  const [url, setUrl] = useState(c.url);
  const [organizer, setOrganizer] = useState(c.organizer ?? "");
  const [mode, setMode] = useState<Mode>(c.mode);
  const [location, setLocation] = useState(c.location ?? "");
  const [prize, setPrize] = useState(c.prize ?? "");
  const [themes, setThemes] = useState(c.themes.join(", "));
  const [dates, setDates] = useState<Record<DateField, string>>(
    () => Object.fromEntries(DATE_FIELDS.map((f) => [f, isoToLocalInput(c[f], tz)])) as Record<DateField, string>,
  );
  const [attach, setAttach] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [err, setErr] = useState<unknown>(null);
  const shownDates = DATE_FIELDS.filter((f) => c[f] || dates[f]);
  const [extraDates, setExtraDates] = useState<DateField[]>([]);

  const edits = (): ImportEdits => {
    const e: ImportEdits = {};
    if (title.trim() !== c.title) e.title = title.trim();
    if (url.trim() !== c.url) e.url = url.trim();
    if ((organizer.trim() || null) !== c.organizer) e.organizer = organizer.trim() || null;
    if (mode !== c.mode) e.mode = mode;
    if ((location.trim() || null) !== c.location) e.location = location.trim() || null;
    if ((prize.trim() || null) !== c.prize) e.prize = prize.trim() || null;
    const th = themes.split(",").map((t) => t.trim()).filter(Boolean);
    if (th.join("|") !== c.themes.join("|")) e.themes = th;
    for (const f of DATE_FIELDS) {
      const was = isoToLocalInput(c[f], tz);
      if (dates[f] !== was) e[f] = dates[f] ? localInputToIso(dates[f], tz) : null;
    }
    return e;
  };

  const save = async (track: boolean) => {
    setBusy(track ? "track" : "save");
    setErr(null);
    try {
      const res = await api.confirmImport(imp.id, { edits: edits(), track: track ? "interested" : null, attach_to: attach.trim() || null });
      onDone({ ...imp, status: "saved", saved_uid: res.uid }, res.uid);
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(null);
    }
  };
  const discard = async () => {
    setBusy("discard");
    try {
      await api.discardImport(imp.id);
      onDone({ ...imp, status: "discarded" }, null);
    } catch (e) {
      setErr(e);
    } finally {
      setBusy(null);
    }
  };

  const id = (k: string) => `imp${imp.id}-${k}`;
  return (
    <article className="card" aria-labelledby={id("h")}>
      <header className="flex flex-wrap items-start justify-between gap-3 border-b border-line px-5 py-4">
        <div className="min-w-0">
          <h3 id={id("h")} className="truncate text-base font-semibold text-ink">
            {c.title}
          </h3>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-muted">
            <SourceBadges sources={[c.source]} size="xs" />
            <ConfidenceChip c={imp.confidence} />
            <span title={formatShort(imp.created_at, tz, now)}>read {relative(imp.created_at, now)}</span>
          </div>
        </div>
      </header>

      {(imp.warnings.length > 0 || imp.notes) && (
        <ul className="space-y-1 border-b border-line bg-warm-soft/40 px-5 py-3 text-sm">
          {imp.notes && <li className="text-ink">{imp.notes}</li>}
          {imp.warnings.map((w) => (
            <li key={w} className="flex gap-2 text-ink">
              <IconAlert width={15} height={15} className="mt-0.5 shrink-0 text-warm" />
              {w}
            </li>
          ))}
        </ul>
      )}

      <div className="grid gap-4 px-5 py-4 sm:grid-cols-2">
        <div className="sm:col-span-2">
          <label htmlFor={id("title")} className="label">Name</label>
          <input id={id("title")} className="field mt-1" value={title} onChange={(e) => setTitle(e.target.value)} />
        </div>
        <div className="sm:col-span-2">
          <label htmlFor={id("url")} className="label">Link</label>
          <input id={id("url")} type="url" className="field mt-1" value={url} placeholder="Needed to save" onChange={(e) => setUrl(e.target.value)} />
        </div>
        <div>
          <label htmlFor={id("org")} className="label">Organizer</label>
          <input id={id("org")} className="field mt-1" value={organizer} onChange={(e) => setOrganizer(e.target.value)} />
        </div>
        <div>
          <label htmlFor={id("prize")} className="label">Prize</label>
          <input id={id("prize")} className="field mt-1" value={prize} onChange={(e) => setPrize(e.target.value)} />
        </div>
        <div>
          <label htmlFor={id("mode")} className="label">Mode</label>
          <select id={id("mode")} className="field mt-1" value={mode} onChange={(e) => setMode(e.target.value as Mode)}>
            {[...MODES, "unknown" as Mode].map((m) => (
              <option key={m} value={m}>
                {MODE_LABEL[m]}
              </option>
            ))}
          </select>
        </div>
        <div>
          <label htmlFor={id("loc")} className="label">Location</label>
          <input id={id("loc")} className="field mt-1" value={location} disabled={mode === "online"} onChange={(e) => setLocation(e.target.value)} />
        </div>
        <div className="sm:col-span-2">
          <label htmlFor={id("themes")} className="label">Themes <span className="font-normal text-faint">(comma-separated)</span></label>
          <input id={id("themes")} className="field mt-1" value={themes} onChange={(e) => setThemes(e.target.value)} />
        </div>
      </div>

      <fieldset className="border-t border-line px-5 py-4">
        <legend className="sr-only">Dates</legend>
        <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
          <h4 className="text-sm font-semibold text-ink">Dates</h4>
          <span className="text-xs text-faint">in {tz.replace(/_/g, " ")}</span>
        </div>
        {[...shownDates, ...extraDates.filter((f) => !shownDates.includes(f))].length === 0 && (
          <p className="mb-3 text-sm text-muted">No dates found. Add at least one deadline so Logr can remind you.</p>
        )}
        <div className="space-y-3">
          {[...shownDates, ...extraDates.filter((f) => !shownDates.includes(f))].map((f) => (
            <div key={f} className="grid gap-1 sm:grid-cols-[11rem_1fr] sm:items-start sm:gap-4">
              <label htmlFor={id(f)} className="pt-2 text-sm font-medium text-ink">
                {fieldLabel(f)}
              </label>
              <div>
                <input id={id(f)} type="datetime-local" className="field max-w-xs" value={dates[f]} onChange={(e) => setDates((d) => ({ ...d, [f]: e.target.value }))} />
                {imp.evidence[f] && (
                  <p className="mt-1 text-xs text-muted">
                    From the post: <q className="italic">{imp.evidence[f]}</q>
                    {c.approx_fields.includes(f) && dates[f] === isoToLocalInput(c[f], tz) && (
                      <span className="text-warm">
                        {" "}
                        · no time given, set to {f === "starts_at" || f === "registration_opens_at" ? "start" : "end"} of day; adjust if you know it
                      </span>
                    )}
                  </p>
                )}
              </div>
            </div>
          ))}
        </div>
        <div className="mt-3 flex flex-wrap gap-2">
          {DATE_FIELDS.filter((f) => !shownDates.includes(f) && !extraDates.includes(f)).map((f) => (
            <button key={f} type="button" className="btn-ghost btn-sm" onClick={() => setExtraDates((x) => [...x, f])}>
              + {fieldLabel(f)}
            </button>
          ))}
        </div>
        {c.rounds.length > 0 && (
          <div className="mt-4">
            <h4 className="text-sm font-semibold text-ink">Rounds</h4>
            <ul className="mt-1 space-y-0.5 text-sm text-muted">
              {c.rounds.map((r) => (
                <li key={r.name}>
                  {r.name}: {formatShort(r.starts_at, tz, now) || "—"} → {formatShort(r.ends_at, tz, now) || "—"}
                </li>
              ))}
            </ul>
          </div>
        )}
      </fieldset>

      <details className="border-t border-line px-5 py-3 text-sm">
        <summary className="cursor-pointer text-muted">Add these dates to a hackathon already in Logr instead</summary>
        <div className="mt-2">
          <label htmlFor={id("attach")} className="label">
            Its id <span className="font-normal text-faint">(e.g. hack2skill:6afb…; shown on its page)</span>
          </label>
          <input id={id("attach")} className="field mt-1 max-w-md" value={attach} onChange={(e) => setAttach(e.target.value)} />
          <p className="mt-1 text-xs text-faint">Useful for Hack2skill events, whose dates are only on pages that need a login.</p>
        </div>
      </details>

      <footer className="flex flex-wrap items-center gap-2 border-t border-line bg-sunken/40 px-5 py-3">
        <button type="button" className="btn-primary" disabled={!!busy} onClick={() => save(true)}>
          {busy === "track" ? "Saving…" : attach.trim() ? "Add dates & track" : "Save & track"}
        </button>
        <button type="button" className="btn-secondary" disabled={!!busy} onClick={() => save(false)}>
          {busy === "save" ? "Saving…" : attach.trim() ? "Add dates" : "Save"}
        </button>
        <button type="button" className="btn-ghost ml-auto text-muted" disabled={!!busy} onClick={discard}>
          Discard
        </button>
        <div className="w-full">
          <InlineError error={err} />
        </div>
      </footer>
    </article>
  );
}

// --- page ------------------------------------------------------------------------------------

function Bookmarklet() {
  const ref = useRef<HTMLAnchorElement>(null);
  useEffect(() => {
    // React blocks javascript: URLs in href, so set it directly.
    const origin = window.location.origin;
    const code = `javascript:(()=>{const s=String(getSelection()).slice(0,20000);location.href='${origin}/add/?url='+encodeURIComponent(location.href)+(s?'&text='+encodeURIComponent(s):'')})()`;
    ref.current?.setAttribute("href", code);
  }, []);
  return (
    <p className="text-sm text-muted">
      Drag{" "}
      <a ref={ref} className="btn-secondary btn-sm inline-flex cursor-grab" onClick={(e) => e.preventDefault()} title="Drag me to your bookmarks bar">
        Save to Logr
      </a>{" "}
      to your bookmarks bar. On a LinkedIn post (or any page), select the post&apos;s text, click the bookmark, and it opens here filled in.
    </p>
  );
}

function AddPage() {
  const [status, setStatus] = useState<ExtractStatus | null>(null);
  const [pending, setPending] = useState<ImportOut[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [saved, setSaved] = useState<{ title: string; uid: string } | null>(null);

  const load = useCallback(async () => {
    setError(null);
    try {
      const [st, list] = await Promise.all([api.extractStatus(), api.imports()]);
      setStatus(st);
      setPending(list);
    } catch (e) {
      setError(e);
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);

  return (
    <>
      <PageHeader
        title="Add a hackathon"
        subtitle="For hackathons on LinkedIn, club pages or anywhere Logr doesn't sync from. Paste the post and Logr reads the details; you check them before anything is saved."
      />
      {error && !(error instanceof ApiError && error.status === 401) ? (
        <ErrorState error={error} onRetry={load} />
      ) : (
        <div className="space-y-8">
          <AddForm
            status={status}
            onCreated={(imp) => {
              setSaved(null);
              setPending((p) => [imp, ...(p ?? [])]);
              setStatus((s) => (s && imp.candidate && imp.candidate.source !== "manual" ? { ...s, used_last_hour: s.used_last_hour + 1 } : s));
            }}
          />
          {saved && (
            <p className="flex items-center gap-2 rounded-lg bg-good-soft px-4 py-2.5 text-sm text-ink" role="status">
              <IconCheck width={16} height={16} className="text-good" />
              Saved <strong className="font-semibold">{saved.title}</strong>.
              <Link className="link" href={`/hackathon/?uid=${encodeURIComponent(saved.uid)}`}>
                Open it
              </Link>
            </p>
          )}
          <PageSection id="review-h" title="Waiting for your review">
            {pending === null ? (
              <Skeleton className="h-40 w-full" />
            ) : pending.length === 0 ? (
              <EmptyState title="Nothing to review">Hackathons you add appear here so you can check them before saving.</EmptyState>
            ) : (
              <div className="space-y-6">
                {pending.map((imp) => (
                  <ReviewCard
                    key={imp.id}
                    imp={imp}
                    onDone={(done, uid) => {
                      setPending((p) => (p ?? []).filter((x) => x.id !== done.id));
                      if (uid) setSaved({ title: done.candidate.title, uid });
                    }}
                  />
                ))}
              </div>
            )}
          </PageSection>
          <PageSection id="bm-h" title="Save from any page">
            <div className="card px-5 py-4">
              <Bookmarklet />
            </div>
          </PageSection>
        </div>
      )}
    </>
  );
}

export default function Page() {
  useDocTitle("Add a hackathon");
  return (
    <Suspense fallback={null}>
      <RequireUser what="add hackathons">
        <AddPage />
      </RequireUser>
    </Suspense>
  );
}
