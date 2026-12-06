"use client";

// Building blocks for the privacy, terms and contact pages (Phase 7.4). The
// page text is static (pre-rendered); the operator's details and the facts
// that depend on this server's settings come from GET /api/site at run time.

import type { ReactNode } from "react";
import { SOURCE_LABEL } from "@/lib/labels";
import { useSite, type SiteInfo } from "@/lib/site";

/** Shown at the top of every legal page until the operator has reviewed it. */
export function DraftNotice() {
  return (
    <div role="note" className="mb-8 rounded-xl border border-warm/30 bg-warm-soft px-4 py-3 text-sm text-ink">
      <span className="font-semibold">Draft: the operator must review this; not legal advice.</span> This text was
      written to match what this version of Logr does. Whoever runs this server must check it, fill in the parts
      marked for them, and take responsibility for it.
    </div>
  );
}

export function LegalPage({ title, intro, children }: { title: string; intro: ReactNode; children: ReactNode }) {
  return (
    <article className="mx-auto max-w-3xl">
      <h1 className="text-2xl font-semibold tracking-tight text-ink sm:text-[1.7rem]">{title}</h1>
      <p className="mt-2 text-sm text-muted">{intro}</p>
      <div className="mt-6">
        <DraftNotice />
      </div>
      <div className="space-y-10 text-[15px] leading-relaxed text-ink [&_a]:text-accent [&_a]:underline [&_a]:underline-offset-2 [&_code]:rounded [&_code]:bg-sunken [&_code]:px-1 [&_code]:text-[13px] [&_li]:mt-1.5 [&_p]:mt-3 [&_ul]:mt-3 [&_ul]:list-disc [&_ul]:pl-5">
        {children}
      </div>
    </article>
  );
}

export function Section({ id, title, children }: { id: string; title: string; children: ReactNode }) {
  return (
    <section aria-labelledby={id}>
      <h2 id={id} className="text-lg font-semibold tracking-tight">
        {title}
      </h2>
      {children}
    </section>
  );
}

/** A part the operator has to fill in or confirm before publishing. */
export function ForOperator({ children }: { children: ReactNode }) {
  return <span className="rounded bg-warm-soft px-1 text-warm">[Operator: {children}]</span>;
}

function Loading() {
  return <span className="skeleton inline-block h-4 w-24 align-middle" aria-label="loading" />;
}

function useField<T>(pick: (s: SiteInfo) => T): { value: T | undefined; failed: boolean } {
  const { site, error } = useSite();
  return { value: site ? pick(site) : undefined, failed: !!error && !site };
}

export function OperatorName({ fallback = "the person or organisation running this Logr server" }: { fallback?: string }) {
  const { value, failed } = useField((s) => s.operator.name);
  if (value === undefined && !failed) return <Loading />;
  return <span className="font-medium">{value || fallback}</span>;
}

function Mail({ address }: { address: string }) {
  return <a href={`mailto:${address}`}>{address}</a>;
}

export function ContactEmail() {
  const { value, failed } = useField((s) => s.operator.contact_email);
  if (value === undefined && !failed) return <Loading />;
  if (!value)
    return (
      <span>
        the address the operator publishes <ForOperator>set LOGR_CONTACT_EMAIL</ForOperator>
      </span>
    );
  return <Mail address={value} />;
}

export function GrievanceContact() {
  const { value, failed } = useField((s) => s.operator);
  if (value === undefined && !failed) return <Loading />;
  if (!value?.grievance_email)
    return (
      <span>
        the operator <ForOperator>set LOGR_GRIEVANCE_NAME and LOGR_GRIEVANCE_EMAIL, or LOGR_CONTACT_EMAIL</ForOperator>
      </span>
    );
  return (
    <span>
      {value.grievance_name ? <span className="font-medium">{value.grievance_name}</span> : "the operator"} (
      <Mail address={value.grievance_email} />)
    </span>
  );
}

type RetentionKey = keyof SiteInfo["retention"];

/** A retention period as the code has it, e.g. "14 days". */
export function Period({ k, unit = "days" }: { k: RetentionKey; unit?: "days" | "hours" }) {
  const { value, failed } = useField((s) => s.retention[k]);
  if (value === undefined) return failed ? <span>a limited time</span> : <Loading />;
  return (
    <span className="font-medium">
      {value} {value === 1 ? unit.slice(0, -1) : unit}
    </span>
  );
}

function list(items: string[]): string {
  if (items.length <= 1) return items.join("");
  return `${items.slice(0, -1).join(", ")} and ${items[items.length - 1]}`;
}

export function EnabledSources() {
  const { value, failed } = useField((s) => s.sources);
  if (value === undefined) return failed ? <span>the sources this server is set to use</span> : <Loading />;
  if (!value.length) return <span>no sources at the moment</span>;
  return <span>{list(value.map((s) => SOURCE_LABEL[s] ?? s))}</span>;
}

/** Which sign-in providers this server offers (none in single-user mode). */
export function SignInProviders() {
  const { value, failed } = useField((s) => s.sign_in);
  if (value === undefined) return failed ? <span>GitHub or Google</span> : <Loading />;
  if (!value.length) return <span>none (this server runs in single-user mode, without sign-in)</span>;
  return <span>{list(value.map((p) => (p === "github" ? "GitHub" : p === "google" ? "Google" : p)))}</span>;
}

/** "(not set up on this server)" after a reminder channel the server can't deliver. */
export function ChannelState({ channel }: { channel: keyof SiteInfo["channels"] }) {
  const { value } = useField((s) => s.channels[channel]);
  if (value === false) return <span className="text-muted"> (not set up on this server)</span>;
  return null;
}

/** "(not used on this server)" when reading hackathons from text isn't set up. */
export function ExtractionState() {
  const { value } = useField((s) => s.extraction);
  if (value === false) return <span className="text-muted"> (not used on this server)</span>;
  return null;
}

/** Phase 10.1: who the text goes to, from the server's LOGR_LLM_* settings (never the model or key). */
export function ExtractionProvider() {
  const { value, failed } = useField((s) => s.extraction_provider);
  if (value === undefined) return failed ? <span>the AI provider this server is set to use</span> : <Loading />;
  if (value === null) return <span>no provider at the moment (reading text is off on this server)</span>;
  if (value.host === null)
    return <span>a model server that the operator runs on their own network, so the text doesn&apos;t leave it</span>;
  if (value.preset === "openrouter")
    return (
      <span>
        OpenRouter (<span className="font-medium">{value.host}</span>), which passes it to one of the companies that
        host the model; Logr asks OpenRouter to use only hosts that don&apos;t keep or train on what they are sent
      </span>
    );
  return (
    <span>
      the provider at <span className="font-medium">{value.host}</span>
      {value.preset === "nim" ? " (NVIDIA NIM)" : ""}
    </span>
  );
}
