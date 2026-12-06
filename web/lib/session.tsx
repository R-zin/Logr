"use client";

import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { api, ApiError, type Me, type Prefs } from "./api";
import { browserTz } from "./time";

/** Why the server refused a sign-in (``?login_error=`` after the OAuth callback). */
export type LoginRefusal = "account_disabled" | "invite_required" | "invite_invalid" | "not_allowed" | "signup_closed";

const INVITE_KEY = "logr_invite";

function stored(): string | null {
  try {
    return sessionStorage.getItem(INVITE_KEY);
  } catch {
    return null;
  }
}

function store(v: string | null) {
  try {
    if (v) sessionStorage.setItem(INVITE_KEY, v);
    else sessionStorage.removeItem(INVITE_KEY);
  } catch {
    /* private mode: the invite only lasts this page */
  }
}

interface SessionValue {
  /** null until /api/me has answered. */
  me: Me | null;
  meError: ApiError | null;
  loading: boolean;
  signedIn: boolean;
  prefs: Prefs | null;
  /** Display timezone: the `tz` pref when signed in, else the browser's. */
  tz: string;
  refresh: () => Promise<void>;
  setPrefs: (p: Prefs) => void;
  /** An invite code from an invite link, sent along when signing in. */
  invite: string | null;
  loginError: LoginRefusal | null;
  dismissLoginError: () => void;
}

const SessionContext = createContext<SessionValue | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [meError, setMeError] = useState<ApiError | null>(null);
  const [prefs, setPrefs] = useState<Prefs | null>(null);
  const [loading, setLoading] = useState(true);
  const [fallbackTz, setFallbackTz] = useState("UTC");
  const [invite, setInvite] = useState<string | null>(null);
  const [loginError, setLoginError] = useState<LoginRefusal | null>(null);

  const refresh = useCallback(async () => {
    try {
      const m = await api.me();
      setMe(m);
      setMeError(null);
      if (m.user) {
        store(null); // signed in: the invite (if any) has been used
        setInvite(null);
        try {
          setPrefs(await api.prefs());
        } catch {
          setPrefs(null);
        }
      } else {
        setPrefs(null);
      }
    } catch (e) {
      setMeError(e instanceof ApiError ? e : new ApiError(0, String(e)));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    setFallbackTz(browserTz());
    // ?invite= (an invite link) and ?login_error= (a refused sign-in) are read
    // once and taken out of the address bar, so they aren't bookmarked or shared.
    const url = new URL(window.location.href);
    const inv = url.searchParams.get("invite");
    const err = url.searchParams.get("login_error") as LoginRefusal | null;
    if (inv) store(inv);
    if (err === "invite_invalid") store(null);
    setInvite(stored());
    setLoginError(err);
    if (inv || err) {
      url.searchParams.delete("invite");
      url.searchParams.delete("login_error");
      window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
    }
    void refresh();
  }, [refresh]);

  const value = useMemo<SessionValue>(
    () => ({
      me,
      meError,
      loading,
      signedIn: !!me?.user,
      prefs,
      tz: prefs?.tz?.value || fallbackTz,
      refresh,
      setPrefs,
      invite,
      loginError,
      dismissLoginError: () => setLoginError(null),
    }),
    [me, meError, loading, prefs, fallbackTz, refresh, invite, loginError],
  );

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionValue {
  const v = useContext(SessionContext);
  if (!v) throw new Error("useSession outside SessionProvider");
  return v;
}

/** Re-renders every `ms` so relative times stay fresh. */
export function useNow(ms = 60_000): Date {
  const [now, setNow] = useState(() => new Date());
  useEffect(() => {
    const t = setInterval(() => setNow(new Date()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}
