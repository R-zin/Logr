"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { api, type PrefKey } from "@/lib/api";
import { useSession } from "@/lib/session";
import { InlineError, PageSection, SavedNote } from "./ui";

/** Phase 8.2: the profile behind the "may not be eligible" badges. */
const KEYS = ["profile_student", "profile_country", "profile_age", "skills"] as const satisfies readonly PrefKey[];
type Key = (typeof KEYS)[number];
type Values = Record<Key, string>;

function fromPrefs(prefs: ReturnType<typeof useSession>["prefs"]): Values {
  const v = (k: Key) => prefs?.[k]?.value ?? "";
  return { profile_student: v("profile_student"), profile_country: v("profile_country"), profile_age: v("profile_age"), skills: v("skills") };
}

export function ProfileSettings({ className }: { className?: string }) {
  const { prefs, setPrefs } = useSession();
  const [form, setForm] = useState<Values>(() => fromPrefs(prefs));
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<{ key: Key; err: unknown } | null>(null);
  const stored = fromPrefs(prefs);
  const changed = KEYS.filter((k) => form[k].trim() !== stored[k]);

  useEffect(() => {
    setForm(fromPrefs(prefs));
  }, [prefs]);

  const set = (k: Key) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
    setSaved(false);
    setForm((f) => ({ ...f, [k]: e.target.value }));
  };

  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    setSaved(false);
    let failed: { key: Key; err: unknown } | null = null;
    for (const k of changed) {
      try {
        const v = form[k].trim();
        if (v) await api.setPref(k, v);
        else await api.unsetPref(k);
      } catch (err) {
        failed = { key: k, err };
        break;
      }
    }
    try {
      setPrefs(await api.prefs());
    } catch {
      /* the values on screen stay as typed */
    }
    setError(failed);
    setSaved(!failed);
    setBusy(false);
  };

  const err = (k: Key) => (error?.key === k ? <InlineError error={error.err} /> : null);
  return (
    <PageSection
      id="profile-h"
      title="Profile"
      className={className}
      subtitle={
        <>
          Optional. Compared with what a listing says about who can take part, to show a “may not be eligible” badge. It never
          hides a listing, and only you see it (<Link href="/privacy/" className="link">privacy</Link>).
        </>
      }
    >
      <form className="card grid gap-4 px-5 py-5 sm:grid-cols-2" onSubmit={save}>
        <div>
          <label className="label" htmlFor="profile-student">
            Are you a student?
          </label>
          <select id="profile-student" className="field" value={form.profile_student} onChange={set("profile_student")}>
            <option value="">Not set</option>
            <option value="true">Yes</option>
            <option value="false">No</option>
          </select>
          {err("profile_student")}
        </div>
        <div>
          <label className="label" htmlFor="profile-country">
            Country (two-letter code)
          </label>
          <input
            id="profile-country"
            className="field uppercase"
            maxLength={2}
            autoCapitalize="characters"
            placeholder="IN"
            value={form.profile_country}
            onChange={set("profile_country")}
          />
          {err("profile_country")}
        </div>
        <div>
          <label className="label" htmlFor="profile-age">
            Age
          </label>
          <input
            id="profile-age"
            className="field"
            type="number"
            inputMode="numeric"
            min={10}
            max={100}
            value={form.profile_age}
            onChange={set("profile_age")}
          />
          {err("profile_age")}
        </div>
        <div>
          <label className="label" htmlFor="profile-skills">
            Skills
          </label>
          <input
            id="profile-skills"
            className="field"
            placeholder="python, design, pitching"
            value={form.skills}
            onChange={set("skills")}
          />
          <p className="mt-1 text-xs text-faint">Comma-separated, up to 20. Kept with your profile; nothing uses them yet.</p>
          {err("skills")}
        </div>
        <div className="flex items-center gap-3 sm:col-span-2">
          <button type="submit" className="btn-primary" disabled={busy || changed.length === 0}>
            {busy ? "Saving…" : "Save profile"}
          </button>
          <SavedNote show={saved} />
        </div>
      </form>
    </PageSection>
  );
}
