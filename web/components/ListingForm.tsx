"use client";

import { useState, type ReactNode } from "react";
import { ApiError, MODES, type ListingIn, type ListingOut, type Mode } from "@/lib/api";
import { MODE_LABEL } from "@/lib/labels";
import { dayParts, parse, ymd, zonedToUtcIso } from "@/lib/time";
import { cx } from "./ui";

/** Phase 8.4: the form for a hackathon someone types in (added by hand,
 * suggested for everyone, or corrected by an admin). Dates are entered in the
 * display timezone and sent as UTC. */

const DATES: Array<[keyof ListingIn, string, string]> = [
  ["registration_opens_at", "Registration opens", "opens"],
  ["registration_closes_at", "Registration closes", "closes"],
  ["submission_deadline", "Submission deadline", "due"],
  ["starts_at", "Starts", "starts"],
  ["ends_at", "Ends", "ends"],
];

/** UTC ISO → the "YYYY-MM-DDTHH:MM" a datetime-local input shows, in `tz`. */
export function toLocalInput(iso: string | null | undefined, tz: string): string {
  const d = parse(iso);
  if (!d) return "";
  const p = dayParts(d, tz);
  return `${ymd(p.y, p.m, p.d)}T${String(p.hh).padStart(2, "0")}:${String(p.mm).padStart(2, "0")}`;
}

/** A datetime-local value in `tz` → UTC ISO (null when empty or malformed). */
export function fromLocalInput(v: string, tz: string): string | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/.exec(v);
  return m ? zonedToUtcIso(+m[1], +m[2], +m[3], +m[4], +m[5], tz) : null;
}

/** The typed-in fields of a listing, for editing it. */
export function listingIn(h: ListingOut): ListingIn {
  return {
    title: h.title,
    url: h.url,
    organizer: h.organizer,
    mode: h.mode,
    location: h.location,
    prize: h.prize,
    themes: h.themes,
    team_size_min: h.team_size_min,
    team_size_max: h.team_size_max,
    kind: h.kind,
    registration_opens_at: h.registration_opens_at,
    registration_closes_at: h.registration_closes_at,
    submission_deadline: h.submission_deadline,
    starts_at: h.starts_at,
    ends_at: h.ends_at,
  };
}

/** The server's message without pydantic's "Value error, " prefix. */
export function problem(e: unknown): string | null {
  if (!e) return null;
  const msg = e instanceof ApiError ? e.detail : e instanceof Error ? e.message : String(e);
  return msg.replace(/Value error, /g, "");
}

export function ListingForm({
  initial,
  tz,
  idPrefix,
  submitLabel,
  onSubmit,
  onCancel,
  children,
}: {
  initial?: ListingIn;
  tz: string;
  idPrefix: string;
  submitLabel: string;
  onSubmit: (listing: ListingIn) => Promise<void>;
  onCancel?: () => void;
  /** Extra controls shown above the buttons (who sees it, credit). */
  children?: ReactNode;
}) {
  const [title, setTitle] = useState(initial?.title ?? "");
  const [url, setUrl] = useState(initial?.url ?? "");
  const [organizer, setOrganizer] = useState(initial?.organizer ?? "");
  const [mode, setMode] = useState<Mode>(initial?.mode ?? "unknown");
  const [location, setLocation] = useState(initial?.location ?? "");
  const [prize, setPrize] = useState(initial?.prize ?? "");
  const [themes, setThemes] = useState((initial?.themes ?? []).join(", "));
  const [teamMin, setTeamMin] = useState(initial?.team_size_min?.toString() ?? "");
  const [teamMax, setTeamMax] = useState(initial?.team_size_max?.toString() ?? "");
  const [dates, setDates] = useState<Record<string, string>>(() =>
    Object.fromEntries(DATES.map(([k]) => [k, toLocalInput(initial?.[k] as string | null | undefined, tz)])),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const id = (k: string) => `${idPrefix}-${k}`;
  const num = (v: string) => (v.trim() ? Number(v) : null);

  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      await onSubmit({
        title: title.trim(),
        url: url.trim(),
        organizer: organizer.trim() || null,
        mode,
        location: location.trim() || null,
        prize: prize.trim() || null,
        themes: themes.split(",").map((t) => t.trim()).filter(Boolean),
        team_size_min: num(teamMin),
        team_size_max: num(teamMax),
        kind: initial?.kind ?? null,
        ...Object.fromEntries(DATES.map(([k]) => [k, fromLocalInput(dates[k], tz)])),
      });
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  const text = (k: string, label: string, value: string, set: (v: string) => void, props: Record<string, unknown> = {}) => (
    <div>
      <label htmlFor={id(k)} className="text-xs text-muted">
        {label}
      </label>
      <input id={id(k)} className="field mt-1 w-full" value={value} onChange={(e) => set(e.target.value)} maxLength={200} {...props} />
    </div>
  );

  return (
    <form
      className="space-y-4"
      onSubmit={(e) => {
        e.preventDefault();
        void submit();
      }}
    >
      <div className="grid gap-4 sm:grid-cols-2">
        {text("title", "Name", title, setTitle, { required: true, placeholder: "Garage Hack 2027" })}
        {text("url", "Link (https://)", url, setUrl, { required: true, type: "url", maxLength: 500, placeholder: "https://…" })}
        {text("organizer", "Organizer", organizer, setOrganizer)}
        <div>
          <label htmlFor={id("mode")} className="text-xs text-muted">
            Mode
          </label>
          <select id={id("mode")} className="field mt-1 w-full" value={mode} onChange={(e) => setMode(e.target.value as Mode)}>
            {[...MODES, "unknown" as Mode].map((m) => (
              <option key={m} value={m}>
                {m === "unknown" ? "Not sure" : MODE_LABEL[m]}
              </option>
            ))}
          </select>
        </div>
        {text("location", "Location", location, setLocation, { placeholder: "City, or leave empty for online" })}
        {text("prize", "Prize", prize, setPrize, { placeholder: "$5,000 or ₹50,000" })}
        {text("themes", "Themes (comma-separated)", themes, setThemes, { maxLength: 600, placeholder: "AI, Health" })}
        <div className="grid grid-cols-2 gap-3">
          {text("team-min", "Smallest team", teamMin, setTeamMin, { type: "number", min: 1, max: 100 })}
          {text("team-max", "Largest team", teamMax, setTeamMax, { type: "number", min: 1, max: 100 })}
        </div>
      </div>
      <fieldset>
        <legend className="text-xs font-medium text-muted">Dates (in {tz})</legend>
        <div className="mt-1 grid gap-3 sm:grid-cols-3">
          {DATES.map(([k, label, short]) => (
            <div key={k}>
              <label htmlFor={id(short)} className="text-xs text-muted">
                {label}
              </label>
              <input
                id={id(short)}
                type="datetime-local"
                className="field mt-1 w-full"
                value={dates[k]}
                onChange={(e) => setDates((d) => ({ ...d, [k]: e.target.value }))}
              />
            </div>
          ))}
        </div>
      </fieldset>
      {children}
      {error ? (
        <p role="alert" className="text-sm text-warm">
          {problem(error)}
        </p>
      ) : null}
      <div className="flex flex-wrap gap-2">
        <button type="submit" className={cx("btn-primary")} disabled={busy || !title.trim() || !url.trim()}>
          {busy ? "Saving…" : submitLabel}
        </button>
        {onCancel && (
          <button type="button" className="btn-ghost" onClick={onCancel}>
            Cancel
          </button>
        )}
      </div>
    </form>
  );
}
