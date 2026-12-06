"use client";

import { useRouter, useSearchParams } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { ingestApi, type Confidence, type DraftField, type IngestDraft, type ListingIn } from "@/lib/api";
import { MODE_LABEL } from "@/lib/labels";
import { useSite } from "@/lib/site";
import { formatDateTime, relative } from "@/lib/time";
import { useWorkspace } from "@/lib/workspace";
import { CreditChoice, useCanCredit } from "./Contributions";
import { ListingForm, problem } from "./ListingForm";
import { cx } from "./ui";

/** Phase 10.1-10.2: paste an announcement or give a link; Logr's AI provider
 * reads it into a draft, shown with how sure it is of each field and the words
 * each was read from. Nothing is saved until the user confirms (and may edit)
 * it. Shown only when the server has extraction set up (`/api/site`). */

const LABELS: Array<[string, string]> = [
  ["title", "Name"],
  ["url", "Link"],
  ["organizer", "Organizer"],
  ["mode", "Mode"],
  ["location", "Location"],
  ["kind", "Kind of event"],
  ["prize", "Prize"],
  ["themes", "Themes"],
  ["team_size_min", "Smallest team"],
  ["team_size_max", "Largest team"],
  ["registration_opens_at", "Registration opens"],
  ["registration_closes_at", "Registration closes"],
  ["submission_deadline", "Submission deadline"],
  ["starts_at", "Starts"],
  ["ends_at", "Ends"],
  ["eligibility", "Eligibility (shown only, not saved)"],
  ["entry_fee", "Entry fee (shown only, not saved)"],
];
const DATE_KEYS = new Set(["registration_opens_at", "registration_closes_at", "submission_deadline", "starts_at", "ends_at"]);
const CONFIDENCE: Record<Confidence, [string, string]> = {
  high: ["Sure", "bg-good-soft text-good"],
  medium: ["Fairly sure", "bg-sunken text-muted"],
  low: ["Not sure: check it", "bg-warm-soft text-warm"],
};

function shown(d: IngestDraft, key: string, tz: string): string | null {
  const v = (key in d.hints ? d.hints[key as keyof IngestDraft["hints"]] : d.values[key as keyof IngestDraft["values"]]) as unknown;
  if (v === null || v === undefined || v === "" || (Array.isArray(v) && !v.length) || (key === "mode" && v === "unknown")) return null;
  if (DATE_KEYS.has(key)) return formatDateTime(v as string, tz);
  if (key === "mode") return MODE_LABEL[v as keyof typeof MODE_LABEL] ?? String(v);
  if (Array.isArray(v)) return v.join(", ");
  return key === "kind" ? String(v).replace(/_/g, " ") : String(v);
}

function FieldRow({ label, value, info }: { label: string; value: string; info?: DraftField }) {
  const [text, color] = info ? CONFIDENCE[info.confidence] : ["", ""];
  return (
    <div className="py-2.5">
      <dt className="text-xs text-muted">{label}</dt>
      <dd className="mt-0.5 text-sm">
        <span className="font-medium">
          {info?.approximate ? "~" : ""}
          {value}
        </span>
        {info?.tz && <span className="ml-1 text-xs text-muted">(read in {info.tz})</span>}
        {info && <span className={cx("chip ml-2 text-[11px] font-medium", color)}>{text}</span>}
        {info?.approximate && <span className="chip ml-1 bg-sunken text-[11px] text-muted">Approximate</span>}
        {info?.evidence && (
          <blockquote className="mt-1 border-l-2 border-line pl-2 text-xs text-muted">
            <span className="sr-only">Read from: </span>“{info.evidence}”
          </blockquote>
        )}
        {info?.evidence_found === false && (
          <p className="mt-1 text-xs text-warm">{info.evidence ? "These words aren't in the text: check this value." : "No words from the text back this value: check it."}</p>
        )}
      </dd>
    </div>
  );
}

function initialListing(d: IngestDraft): ListingIn {
  return { ...d.values, title: d.values.title ?? "", url: d.values.url ?? "" };
}

function DraftReview({ draft, tz, onDone }: { draft: IngestDraft; tz: string; onDone: () => void }) {
  const router = useRouter();
  const ws = useWorkspace();
  const canCredit = useCanCredit();
  const [anyway, setAnyway] = useState(false);
  const [suggest, setSuggest] = useState(false);
  const [credit, setCredit] = useState(false);
  const [board, setBoard] = useState("none");
  const [discardError, setDiscardError] = useState<unknown>(null);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), [draft.id]);
  const boards = ws.enabled ? (ws.list ?? []).filter((w) => w.role !== "viewer") : [];
  const rows = LABELS.map(([k, label]) => [k, label, shown(draft, k, tz)] as const).filter(([, , v]) => v !== null);

  return (
    <div className="mt-6 border-t border-line pt-5" data-testid="draft-review">
      <h3 ref={heading} tabIndex={-1} className="text-base font-semibold outline-none">
        Check what Logr read
      </h3>
      <p className="mt-1 text-sm text-muted">
        Nothing is saved yet. Compare each value with the words it was read from, correct anything below, then save.
      </p>
      {!draft.is_hackathon && (
        <div role="alert" className="mt-3 rounded-lg bg-warm-soft px-4 py-3 text-sm text-warm">
          This doesn&apos;t look like a hackathon{draft.reason ? `: ${draft.reason}` : ""}.
          <label className="mt-2 flex items-start gap-2 text-ink">
            <input type="checkbox" className="mt-1" checked={anyway} onChange={(e) => setAnyway(e.target.checked)} />
            <span>It is one: let me save it anyway</span>
          </label>
        </div>
      )}
      {draft.warnings.length > 0 && (
        <div className="mt-3 rounded-lg border border-line px-4 py-3">
          <p className="text-sm font-medium">Check these</p>
          <ul className="mt-1 list-disc space-y-1 pl-5 text-sm text-muted">
            {draft.warnings.map((w) => (
              <li key={w}>{w}</li>
            ))}
          </ul>
        </div>
      )}
      <dl className="mt-3 divide-y divide-line" aria-label="What Logr read">
        {rows.length ? rows.map(([k, label, v]) => <FieldRow key={k} label={label} value={v as string} info={draft.fields[k]} />) : (
          <p className="py-2 text-sm text-muted">Logr found no details in it.</p>
        )}
      </dl>
      <h4 className="mt-5 text-sm font-semibold">Correct and save</h4>
      <div className="mt-3">
        <ListingForm
          key={draft.id}
          initial={initialListing(draft)}
          tz={tz}
          idPrefix={`draft-${draft.id}`}
          submitLabel={suggest ? "Save for me and suggest for everyone" : "Save for me"}
          onSubmit={async (listing) => {
            const track = board !== "none";
            const r = await ingestApi.save(
              draft.id,
              { listing, override_not_hackathon: !draft.is_hackathon && anyway, suggest, credit: suggest && credit && canCredit, track },
              track && board !== "mine" ? Number(board) : null,
            );
            router.push(`/hackathon/?uid=${encodeURIComponent(r.hackathon.uid)}`);
          }}
          onCancel={async () => {
            setDiscardError(null);
            try {
              await ingestApi.discard(draft.id);
              onDone();
            } catch (e) {
              setDiscardError(e);
            }
          }}
        >
          <div className="grid gap-3 sm:grid-cols-2">
            <div>
              <label htmlFor={`draft-${draft.id}-track`} className="text-xs text-muted">
                Track it
              </label>
              <select id={`draft-${draft.id}-track`} className="field mt-1 w-full" value={board} onChange={(e) => setBoard(e.target.value)}>
                <option value="none">Not yet</option>
                <option value="mine">On my board</option>
                {boards.map((w) => (
                  <option key={w.id} value={String(w.id)}>
                    On “{w.name}”
                  </option>
                ))}
              </select>
            </div>
            <label className="flex items-start gap-2 self-end text-sm">
              <input type="checkbox" className="mt-1" checked={suggest} onChange={(e) => setSuggest(e.target.checked)} />
              <span>
                Also suggest it for everyone
                <span className="block text-xs text-muted">An administrator reviews it before it joins the public list.</span>
              </span>
            </label>
          </div>
          {suggest && <CreditChoice credit={credit} setCredit={setCredit} id={`draft-${draft.id}-credit`} />}
        </ListingForm>
        <p className="mt-2 text-xs text-muted">Cancel discards the draft.</p>
        {discardError ? (
          <p role="alert" className="text-sm text-warm">
            {problem(discardError)}
          </p>
        ) : null}
      </div>
    </div>
  );
}

export function IngestPanel({ tz, now }: { tz: string; now: Date }) {
  const { site } = useSite();
  const [text, setText] = useState("");
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [draft, setDraft] = useState<IngestDraft | null>(null);
  const [waiting, setWaiting] = useState<IngestDraft[]>([]);
  const on = !!site?.extraction;
  // /add/?draft=ID is where the link in a forwarded-email notice and the browser extension send people
  const wanted = Number(useSearchParams().get("draft")) || null;
  const [opened, setOpened] = useState<{ id: number; note: string } | null>(null);

  const reload = useCallback(() => {
    ingestApi.drafts("pending").then(
      (r) => setWaiting(r.drafts),
      () => setWaiting([]),
    );
  }, []);
  useEffect(() => {
    if (on) reload();
  }, [on, reload]);
  useEffect(() => {
    if (!on || wanted === null) return;
    let live = true;
    ingestApi.get(wanted).then(
      (d) => {
        if (!live) return;
        if (d.status === "pending") setDraft(d);
        else setOpened({ id: wanted, note: `That draft was already ${d.status}.` });
      },
      () => live && setOpened({ id: wanted, note: "Logr has no such draft of yours: it may have been deleted." }),
    );
    return () => {
      live = false;
    };
  }, [on, wanted]);
  if (!on) return null;

  const read = async () => {
    setBusy(true);
    setError(null);
    try {
      const d = await ingestApi.read(text.trim() ? { text, tz } : { url: url.trim(), tz });
      setDraft(d);
      reload();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const days = site?.retention.draft_days;

  return (
    <section className="card mb-6 px-5 py-5" aria-labelledby="ingest-h">
      <h2 id="ingest-h" className="text-base font-semibold">
        From text or a link
      </h2>
      <p className="mt-1 text-sm text-muted" id="ingest-disclosure">
        Paste an announcement, or give the address of its page, and Logr fills in the form for you to check. What you paste,
        or the text of the page, is sent to this server&apos;s AI provider to read it. Logr keeps only the draft (not the
        text){days ? ` for ${days} days` : ""}. LinkedIn posts: paste the text; Logr doesn&apos;t open LinkedIn links.
      </p>
      <form
        className="mt-4 space-y-3"
        onSubmit={(e) => {
          e.preventDefault();
          void read();
        }}
      >
        <div>
          <label htmlFor="ingest-text" className="text-xs text-muted">
            Paste the announcement
          </label>
          <textarea
            id="ingest-text"
            className="field mt-1 min-h-28 w-full"
            value={text}
            onChange={(e) => setText(e.target.value)}
            aria-describedby="ingest-disclosure"
            maxLength={100_000}
            disabled={!!url.trim()}
          />
        </div>
        <div>
          <label htmlFor="ingest-url" className="text-xs text-muted">
            Or the page&apos;s address
          </label>
          <input
            id="ingest-url"
            type="url"
            className="field mt-1 w-full"
            value={url}
            onChange={(e) => setUrl(e.target.value)}
            placeholder="https://…"
            aria-describedby="ingest-disclosure"
            maxLength={500}
            disabled={!!text.trim()}
          />
        </div>
        {error ? (
          <p role="alert" className="text-sm text-warm">
            {problem(error)}
          </p>
        ) : null}
        <button type="submit" className="btn-primary" disabled={busy || (!text.trim() && !url.trim())}>
          {busy ? "Reading…" : "Read it"}
        </button>
        <span className="sr-only" role="status" aria-live="polite">
          {busy ? "Reading, this can take a minute" : ""}
        </span>
      </form>
      {waiting.filter((w) => w.id !== draft?.id).length > 0 && (
        <div className="mt-5">
          <p className="text-sm font-medium">Drafts waiting for you</p>
          <ul className="mt-1 divide-y divide-line text-sm" aria-label="Drafts waiting for you">
            {waiting
              .filter((w) => w.id !== draft?.id)
              .map((w) => (
                <li key={w.id} className="flex flex-wrap items-center justify-between gap-2 py-2">
                  <span>
                    {w.values.title || "Untitled draft"} <span className="text-xs text-muted">{relative(w.created_at, now)}</span>
                  </span>
                  <span className="flex gap-2">
                    <button type="button" className="btn-ghost" onClick={() => setDraft(w)}>
                      Review
                    </button>
                    <button
                      type="button"
                      className="btn-ghost"
                      onClick={() => ingestApi.discard(w.id).then(reload, setError)}
                      aria-label={`Discard the draft ${w.values.title || "without a name"}`}
                    >
                      Discard
                    </button>
                  </span>
                </li>
              ))}
          </ul>
        </div>
      )}
      {opened && !draft && wanted === opened.id && (
        <p className="mt-4 rounded-lg bg-warm-soft px-4 py-2.5 text-sm text-warm" role="status">
          {opened.note}
        </p>
      )}
      {draft && draft.status === "pending" && (
        <DraftReview
          draft={draft}
          tz={tz}
          onDone={() => {
            setDraft(null);
            reload();
          }}
        />
      )}
    </section>
  );
}
