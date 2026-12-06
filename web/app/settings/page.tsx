"use client";

import { Suspense, useEffect, useMemo, useRef, useState } from "react";
import { AccountSettings } from "@/components/AccountSettings";
import { CalendarFeed } from "@/components/CalendarFeed";
import { NotifySettings } from "@/components/NotifySettings";
import { ProfileSettings } from "@/components/ProfileSettings";
import { SyncPanel } from "@/components/SyncPanel";
import { FeedWorkspacesSetting } from "@/components/Workspaces";
import { InputsSettings } from "@/components/Inputs";
import { ErrorState, InlineError, PageHeader, PageSection, SavedNote, SignInButtons, Skeleton, useDocTitle } from "@/components/ui";
import { api, ApiError, type PrefKey, type SavedSearch } from "@/lib/api";
import { useSession } from "@/lib/session";
import { browserTz, listTimeZones } from "@/lib/time";

function useSaver() {
  const { setPrefs } = useSession();
  const [saving, setSaving] = useState<PrefKey | null>(null);
  const [saved, setSaved] = useState<PrefKey | null>(null);
  const [error, setError] = useState<{ key: PrefKey; err: unknown } | null>(null);
  const save = async (key: PrefKey, value: string | null) => {
    setSaving(key);
    setError(null);
    setSaved(null);
    try {
      if (value) await api.setPref(key, value);
      else await api.unsetPref(key);
      setPrefs(await api.prefs());
      setSaved(key);
      setTimeout(() => setSaved((k) => (k === key ? null : k)), 2000);
    } catch (e) {
      setError({ key, err: e });
    } finally {
      setSaving(null);
    }
  };
  return { save, saving, saved, error };
}

const Saved = SavedNote;

function Row({ label, htmlFor, help, children }: { label: string; htmlFor: string; help?: string; children: React.ReactNode }) {
  return (
    <div className="grid gap-2 px-5 py-5 sm:grid-cols-[14rem_minmax(0,1fr)] sm:gap-6">
      <div>
        <label htmlFor={htmlFor} className="text-sm font-medium">
          {label}
        </label>
        {help && <p className="mt-0.5 text-xs text-muted">{help}</p>}
      </div>
      <div className="min-w-0">{children}</div>
    </div>
  );
}

function Preferences() {
  const { prefs, me, loading } = useSession();
  const { save, saving, saved, error } = useSaver();
  const zones = useMemo(() => listTimeZones(), []);
  const [luma, setLuma] = useState("");
  const [searches, setSearches] = useState<SavedSearch[] | null>(null);
  const lumaInit = useRef(false);

  useEffect(() => {
    if (prefs && !lumaInit.current) {
      lumaInit.current = true;
      setLuma(prefs.luma_near?.value ?? "");
    }
  }, [prefs]);
  useEffect(() => {
    if (me?.user) api.searches().then(setSearches, () => setSearches([]));
  }, [me?.user]);

  if (loading)
    return (
      <div className="card space-y-4 p-5">
        <Skeleton className="h-5 w-40" />
        <Skeleton className="h-9 w-full" />
        <Skeleton className="h-9 w-full" />
      </div>
    );
  if (!me?.user)
    return (
      <div className="card px-5 py-6">
        <p className="text-sm text-muted">Sign in to set your timezone, default search, notifications and calendar feed.</p>
        <div className="mt-3">
          <SignInButtons />
        </div>
      </div>
    );
  if (!prefs) return <ErrorState error={new ApiError(0, "Couldn't load preferences.")} />;

  const tz = prefs.tz?.value ?? "";
  const def = prefs.default_search?.value ?? "";
  const errFor = (k: PrefKey) => (error?.key === k ? error.err : null);

  return (
    <div className="card divide-y divide-line">
      <Row label="Timezone" htmlFor="pref-tz" help="Every date in Logr is shown in this zone.">
        <div className="flex items-center gap-3">
          <select
            id="pref-tz"
            className="field max-w-sm"
            value={tz}
            disabled={saving === "tz"}
            onChange={(e) => save("tz", e.target.value || null)}
          >
            <option value="">Browser default ({browserTz()})</option>
            {zones.map((z) => (
              <option key={z} value={z}>
                {z.replace(/_/g, " ")}
              </option>
            ))}
          </select>
          <Saved show={saved === "tz"} />
        </div>
        <InlineError error={errFor("tz")} />
      </Row>
      <Row
        label="Luma places"
        htmlFor="pref-luma"
        help="Cities (slug) or lat,lng to sync Luma events from, separated by “;”."
      >
        <form
          className="flex flex-wrap items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            void save("luma_near", luma.trim() || null);
          }}
        >
          <input
            id="pref-luma"
            className="field max-w-sm flex-1"
            placeholder="bengaluru; 12.97,77.59"
            value={luma}
            onChange={(e) => setLuma(e.target.value)}
          />
          <button type="submit" className="btn-secondary" disabled={saving === "luma_near" || luma.trim() === (prefs.luma_near?.value ?? "")}>
            Save
          </button>
          <Saved show={saved === "luma_near"} />
        </form>
        <InlineError error={errFor("luma_near")} />
      </Row>
      <Row label="Default search" htmlFor="pref-default" help="Applied to Discover when you haven't set any filters.">
        <div className="flex items-center gap-3">
          <select
            id="pref-default"
            className="field max-w-sm"
            value={def}
            disabled={saving === "default_search" || searches === null}
            onChange={(e) => save("default_search", e.target.value || null)}
          >
            <option value="">None</option>
            {(searches ?? []).map((s) => (
              <option key={s.name} value={s.name}>
                {s.name} · {s.description}
              </option>
            ))}
          </select>
          <Saved show={saved === "default_search"} />
        </div>
        {searches?.length === 0 && <p className="mt-1 text-xs text-faint">Save a search on Discover first.</p>}
        <InlineError error={errFor("default_search")} />
      </Row>
    </div>
  );
}

function Settings() {
  const { me } = useSession();
  return (
    <>
      <PageHeader
        title="Settings"
        subtitle={me?.auth_mode === "local" ? "Single-user mode: these preferences are shared with the logr CLI." : "Your preferences, notifications, calendar feed and the state of the data sync."}
      />
      <PageSection id="prefs-h" title="Preferences">
        <Preferences />
      </PageSection>
      {me?.user && (
        <>
          <ProfileSettings className="mt-10" />
          <NotifySettings className="mt-10" />
          <CalendarFeed className="mt-10" />
          <FeedWorkspacesSetting />
          <InputsSettings className="mt-10" />
          <AccountSettings className="mt-10" />
        </>
      )}
      <SyncPanel />
    </>
  );
}

export default function Page() {
  useDocTitle("Settings");
  return (
    <Suspense fallback={null}>
      <Settings />
    </Suspense>
  );
}
