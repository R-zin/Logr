import type { Eligibility, EventKind, Kind, Level, Mode, Money, OpenTo, RoundKind, Sort, Source, Status } from "./api";

export const STATUS_LABEL: Record<Status, string> = {
  interested: "Interested",
  applied: "Applied",
  waitlisted: "Waitlisted",
  accepted: "Accepted",
  registered: "Registered",
  team_formed: "Team formed",
  submitted: "Submitted",
  shortlisted: "Shortlisted",
  won: "Won",
  lost: "Lost",
  rejected: "Rejected",
  withdrawn: "Withdrawn",
};

/** Phase 9.4: payout status of a prize won. */
export const PAYOUT_LABEL: Record<"pending" | "paid", string> = { pending: "Not received yet", paid: "Received" };

export const SOURCE_LABEL: Record<Source, string> = {
  devpost: "Devpost",
  devfolio: "Devfolio",
  unstop: "Unstop",
  hack2skill: "Hack2skill",
  luma: "Luma",
  linkedin: "LinkedIn",
  hackclub: "Hack Club",
  hackquest: "HackQuest",
  mlh: "MLH",
  hackerearth: "HackerEarth",
  manual: "Added by you",
  community: "Community",
};

export const MODE_LABEL: Record<Mode, string> = {
  online: "Online",
  offline: "In person",
  hybrid: "Hybrid",
  unknown: "Mode unknown",
};

export const ROUND_KIND_LABEL: Record<RoundKind, string> = {
  registration: "Registration",
  submission: "Submission",
  judging: "Judging",
  results: "Results",
  event: "Event",
  other: "Other",
};

export const EVENT_KIND_LABEL: Record<EventKind, string> = {
  deadline: "Deadline",
  round_end: "Round ends",
  start: "Starts",
  end: "Ends",
  todo: "To-do",
};

export const DATE_FIELD_LABEL: Record<string, string> = {
  registration_opens_at: "Registration opens",
  registration_closes_at: "Registration closes",
  submission_deadline: "Submission deadline",
  starts_at: "Starts",
  ends_at: "Ends",
  rounds: "Round timeline",
  // Phase 8.3: changes to these are recorded too; their values aren't dates
  prize: "Prize",
  mode: "Mode",
  location: "Location",
  team_size: "Team size",
  winners_announced: "Winners", // Phase 9.4: "not announced" → "announced"
};

/** date_changes fields whose values are text, not times. */
export const TEXT_FIELDS = new Set(["prize", "mode", "location", "team_size", "winners_announced"]);

// --- discovery (Phase 8.2-8.3) ---------------------------------------------

export const KIND_LABEL: Record<Kind, string> = {
  hackathon: "Hackathon",
  ideathon: "Ideathon",
  quiz: "Quiz",
  case_study: "Case study",
  other: "Other",
};

export const OPEN_TO_LABEL: Record<OpenTo, string> = {
  student: "Students",
  professional: "Professionals",
  high_school: "High school students",
};

export const SORT_LABEL: Record<Sort, string> = {
  deadline: "Deadline",
  prize: "Prize",
  newest: "Newest",
  starts: "Starts soonest",
  participants: "Most participants",
  for_you: "For you",
};

const LEVEL_LABEL: Record<Level, string> = {
  high_school: "high school",
  undergrad: "undergraduate",
  grad: "graduate",
  professional: "professional",
};

/** "Free", "INR 199", or null when the source doesn't say. */
export function entryFee(m: Money | null): string | null {
  if (!m) return null;
  return m.amount === 0 ? "Free" : `${m.currency} ${m.amount.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;
}

/** One line of what the source says about who may take part (as `logr show`). */
export function describeEligibility(e: Eligibility | null): string | null {
  if (!e) return null;
  const parts: string[] = [];
  if (e.invite_only) parts.push("invite only");
  if (e.students_only) parts.push("students only");
  if (e.levels.length) parts.push(e.levels.map((l) => LEVEL_LABEL[l] ?? l).join(", "));
  if (e.min_age != null || e.max_age != null) parts.push(`ages ${e.min_age ?? "?"}–${e.max_age ?? "?"}`);
  if (e.countries.length) parts.push(`from ${e.countries.join(", ")}`);
  return parts.length ? capitalize(parts.join("; ")) : e.raw_text;
}

export function sourceLabel(s: string): string {
  return SOURCE_LABEL[s as Source] ?? s;
}

export function statusLabel(s: string): string {
  return STATUS_LABEL[s as Status] ?? s.replace(/_/g, " ");
}

export function fieldLabel(f: string): string {
  return DATE_FIELD_LABEL[f] ?? f.replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
}

export function teamSize(min: number | null, max: number | null): string | null {
  if (min == null && max == null) return null;
  if (min != null && max != null) return min === max ? `${min}` : `${min}–${max}`;
  if (min != null) return `${min}+`;
  return `up to ${max}`;
}

export function capitalize(s: string): string {
  return s ? s[0].toUpperCase() + s.slice(1) : s;
}
