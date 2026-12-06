"use client";

// GET /api/site (Phase 7.4): who runs this server and what it does with data.
// The dashboard is a static export built before the server exists, so the
// privacy, terms and contact pages read the operator's details at run time.

import { useEffect, useState } from "react";
import { request, type Source } from "./api";

export interface SiteInfo {
  /** null fields: the operator hasn't set LOGR_OPERATOR_NAME / LOGR_CONTACT_EMAIL / LOGR_GRIEVANCE_*. */
  operator: {
    name: string | null;
    contact_email: string | null;
    grievance_name: string | null;
    grievance_email: string | null;
  };
  /** Sources this server syncs and lists (LOGR_SOURCES). */
  sources: Source[];
  /** Sign-in providers configured; empty in local mode. */
  sign_in: string[];
  /** Reminder channels this server can deliver. */
  channels: { email: boolean; telegram: boolean; discord: boolean };
  /** Phase 10: whether reading hackathons from text (the LLM extractor, LOGR_LLM_*) is set up. */
  extraction: boolean;
  /** Phase 10.1: who reads the text (null when extraction is off); host null for a server on a private network. */
  extraction_provider: { preset: "openrouter" | "nim" | "custom"; host: string | null } | null;
  /** Retention periods the code uses. */
  retention: {
    session_idle_days: number;
    session_max_days: number;
    sent_log_days: number;
    detail_cache_days: number;
    delisted_listing_days: number;
    email_link_hours: number;
    retry_days: number;
    invite_days: number;
    /** Phase 9.4: how long an untracked hackathon stays in the trash. */
    trash_days: number;
    /** Phase 10: drafts read from text, ids of emails read, the extractor's cache and usage records, ended access tokens. */
    draft_days: number;
    ingest_message_days: number;
    llm_cache_days: number;
    llm_usage_user_days: number;
    llm_usage_days: number;
    api_token_gone_days: number;
  };
}

let pending: Promise<SiteInfo> | null = null;

/** One request per page load, shared by every component that asks. */
export function loadSite(): Promise<SiteInfo> {
  if (!pending) {
    pending = request<SiteInfo>("GET", "/site").catch((e) => {
      pending = null; // let a later render retry
      throw e;
    });
  }
  return pending;
}

export function useSite(): { site: SiteInfo | null; error: unknown } {
  const [site, setSite] = useState<SiteInfo | null>(null);
  const [error, setError] = useState<unknown>(null);
  useEffect(() => {
    let live = true;
    loadSite().then(
      (s) => live && setSite(s),
      (e) => live && setError(e),
    );
    return () => {
      live = false;
    };
  }, []);
  return { site, error };
}
