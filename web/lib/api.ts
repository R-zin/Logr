// Typed client for the Logr HTTP API (docs/API.md). Same origin: `/api/...`.

export type Source =
  | "devpost"
  | "devfolio"
  | "unstop"
  | "hack2skill"
  | "luma"
  | "linkedin"
  | "hackclub"
  | "hackquest"
  | "mlh"
  | "hackerearth"
  | "manual"
  | "community";
export type Mode = "online" | "offline" | "hybrid" | "unknown";
export type Status =
  | "interested"
  | "applied"
  | "waitlisted"
  | "accepted"
  | "registered"
  | "team_formed"
  | "submitted"
  | "shortlisted"
  | "won"
  | "lost"
  | "rejected"
  | "withdrawn";
export type RoundKind = "registration" | "submission" | "judging" | "results" | "event" | "other";
export type EventKind = "deadline" | "round_end" | "start" | "end" | "todo";
export type AuthMode = "local" | "oauth";
export type SignupPolicy = "invite" | "allowlist" | "open" | "closed";
export type Provider = "local" | "github" | "google";

export const SOURCES: Source[] = ["devpost", "devfolio", "unstop", "hack2skill", "luma"];
export const MODES: Mode[] = ["online", "offline", "hybrid"];
export const PIPELINE: Status[] = [
  "interested",
  "applied",
  "waitlisted",
  "accepted",
  "registered",
  "team_formed",
  "submitted",
  "shortlisted",
];
/** Outcomes: nothing left to act on (Phase 9.4 adds rejected). */
export const TERMINAL: Status[] = ["won", "lost", "rejected", "withdrawn"];
export const STATUSES: Status[] = [...PIPELINE, ...TERMINAL];

export interface User {
  id: string;
  provider: Provider;
  login: string;
  name: string;
  avatar_url: string | null;
}

export interface Me {
  user: User | null;
  auth_mode: AuthMode;
  providers: string[];
  is_admin: boolean;
  /** Who may create an account; null in local mode. */
  signup: SignupPolicy | null;
}

export interface Deadline {
  label: string;
  at: string;
  approximate: boolean;
}

export interface AlsoListed {
  uid: string;
  source: Source;
  url: string;
}

export interface ListingOut {
  uid: string;
  title: string;
  url: string;
  organizer: string | null;
  mode: Mode;
  location: string | null;
  themes: string[];
  prize: string | null;
  prize_usd: number | null;
  participants: number | null;
  team_size_min: number | null;
  team_size_max: number | null;
  image_url: string | null;
  source: Source;
  sources: Source[];
  also_listed: AlsoListed[];
  registration_opens_at: string | null;
  registration_closes_at: string | null;
  submission_deadline: string | null;
  starts_at: string | null;
  ends_at: string | null;
  approx_fields: string[];
  next_deadline: Deadline | null;
  tracked_status: Status | null;
  // model v3 (Phase 8.1): null/empty when the source doesn't say
  kind: Kind | null;
  eligibility: Eligibility | null;
  entry_fee: Money | null;
  is_free: boolean | null;
  place: Place | null;
  event_tz: string | null;
  prizes: Prize[];
  application_required: boolean | null;
  links: Links | null;
  winners_announced: boolean | null;
  /** Why the signed-in user may not be eligible: a badge, never a reason to hide. */
  eligibility_warnings: string[];
  /** A listing the signed-in user added by hand (only its owner sees one). */
  owned: boolean;
  /** The login credited for a community listing. */
  suggested_by: string | null;
  // Phase 8.3, per user: first seen by Logr since the user's last look at
  // Discover (lists only); marked "not interested" (seen with include_hidden).
  new: boolean;
  hidden: boolean;
  /** Phase 10.4, with sort=for_you only: 1 to 3 short reasons for its place. */
  reasons?: string[];
}

export type Kind = "hackathon" | "ideathon" | "quiz" | "case_study" | "other";
export const KINDS: Kind[] = ["hackathon", "ideathon", "quiz", "case_study", "other"];
/** GET /api/hackathons ?open_to= */
export type OpenTo = "student" | "professional" | "high_school";
export const OPEN_TO: OpenTo[] = ["student", "professional", "high_school"];
/** GET /api/hackathons ?sort= */
export type Sort = "deadline" | "prize" | "newest" | "starts" | "participants" | "for_you";
export const SORTS: Sort[] = ["deadline", "for_you", "prize", "newest", "starts", "participants"];
export type Level = "high_school" | "undergrad" | "grad" | "professional";

export interface Eligibility {
  invite_only: boolean | null;
  students_only: boolean | null;
  levels: Level[];
  min_age: number | null;
  max_age: number | null;
  /** ISO 3166-1 alpha-2; empty = anywhere or unknown */
  countries: string[];
  raw_text: string | null;
}

export interface Money {
  amount: number;
  /** ISO 4217 */
  currency: string;
}

export interface Place {
  venue: string | null;
  city: string | null;
  region: string | null;
  country_code: string | null;
  lat: number | null;
  lng: number | null;
}

export interface Prize {
  rank: number | null;
  title: string | null;
  amount: number | null;
  currency: string | null;
  non_cash: string | null;
  sponsor: string | null;
}

export interface Links {
  submission: string | null;
  gallery: string | null;
  participants: string | null;
}

/** Filter.to_dict(): unset criteria are omitted. */
export interface FilterDict {
  sources?: Source[];
  modes?: Mode[];
  within_days?: number;
  search?: string;
  include_closed?: boolean;
  themes?: string[];
  region?: string;
  min_prize_usd?: number;
  team_size?: number;
  // Phase 8.2
  free?: boolean;
  kinds?: Kind[];
  /** ISO 3166-1 alpha-2 */
  country?: string;
  open_to?: OpenTo;
  include_invite_only?: boolean;
}

export interface HackathonList {
  items: ListingOut[];
  total: number;
  filter: FilterDict;
  saved: string | null;
  now: string;
  /** What `new` is measured from; null: nothing is new (a first visit). */
  new_since: string | null;
  new_count: number;
  /** Phase 10.4: why sort=for_you kept the deadline order (no history yet, signed out). */
  sort_note?: string | null;
}

export interface Round {
  name: string;
  kind: RoundKind;
  starts_at: string | null;
  ends_at: string | null;
  /** Phase 10.3: read from an event page without a time or a stated zone. */
  approximate?: boolean;
}

export interface DateChange {
  field: string;
  old_value: string | null;
  new_value: string | null;
  changed_at: string;
}

export interface ChecklistItem {
  id: number;
  text: string;
  done: boolean;
  due_at: string | null;
  /** Phase 9.2: the member it's for, on a workspace's board. */
  assignee_id?: string | null;
}

export interface StatusChange {
  old: Status | null;
  new: Status;
  changed_at: string;
  note: string | null;
}

export interface TrackedOut {
  uid: string;
  status: Status;
  added_at: string;
  updated_at: string;
  notes: string;
  repo_url: string | null;
  team: string[];
  checklist: ChecklistItem[];
  next_action: Deadline | null;
  history: StatusChange[];
  hackathon: ListingOut | null;
  // Phase 9.4: submission links, the outcome, housekeeping
  demo_url?: string | null;
  deck_url?: string | null;
  submission_url?: string | null;
  placement?: string | null;
  prize_won?: string | null;
  payout_status?: PayoutStatus | null;
  results_at?: string | null;
  /** Put away: out of the active list, reminders and the calendar feed. */
  archived_at?: string | null;
  /** In the trash since (untracked); it can be restored for the trash period. */
  deleted_at?: string | null;
  /** The notes one by one (`notes` is the same as one text), with who wrote each. */
  note_entries?: NoteOut[];
  /** Phase 9.2: the workspace whose board this is (null: your own). */
  workspace_id?: number | null;
}

// --- Phase 9.4: tracking depth; 9.5: portfolio --------------------------------

export type PayoutStatus = "pending" | "paid";

export interface NoteOut {
  id: number;
  text: string;
  created_at: string;
  edited_at: string | null;
  author_id: string;
  /** In a workspace only the note's author or an owner may edit or delete it. */
  can_edit: boolean;
}

/** What PATCH /tracked/{uid} takes besides status and repo_url (null clears a field). */
export interface TrackedDepthPatch {
  demo_url?: string | null;
  deck_url?: string | null;
  submission_url?: string | null;
  placement?: string | null;
  prize_won?: string | null;
  payout_status?: PayoutStatus | null;
  results_at?: string | null;
  archived?: boolean;
}

export interface PortfolioItem {
  uid: string;
  title: string;
  url: string | null;
  organizer: string | null;
  source: string;
  /** When it ended (or the results date); null if unknown. */
  date: string | null;
  status: Status;
  placement: string | null;
  prize_won: string | null;
  payout_status: PayoutStatus | null;
  results_at: string | null;
  /** repo, demo, deck, submission → URL */
  links: Record<string, string>;
  team: string[];
  archived: boolean;
}

export interface HackathonDetail extends ListingOut {
  rounds: Round[];
  date_changes: DateChange[];
  first_seen_at: string | null;
  last_seen_at: string | null;
  delisted_at: string | null;
  tracking: TrackedOut | null;
}

export interface CalendarEvent {
  uid: string;
  title: string;
  label: string;
  at: string;
  approximate: boolean;
  kind: EventKind;
  tracked_status: Status | null;
}

export interface SyncRun {
  source: string;
  started_at: string | null;
  finished_at: string | null;
  fetched: number | null;
  created: number | null;
  updated: number | null;
  enriched: number | null;
  enrich_errors: number | null;
  delisted: number | null;
  error: string | null;
}

export interface SyncStatus {
  runs: SyncRun[];
  running: boolean;
}

/** Phase 9.1: new matches sent as a digest after each sync, daily, weekly, or not at all. */
export type AlertLevel = "off" | "instant" | "daily" | "weekly";
export const ALERT_LEVELS: AlertLevel[] = ["off", "instant", "daily", "weekly"];

export interface SavedSearch {
  name: string;
  filter: FilterDict;
  description: string;
  is_default: boolean;
  alert: AlertLevel;
}

export type PrefKey =
  | "tz"
  | "luma_near"
  | "default_search"
  | "notify_email"
  | "notify_telegram_chat"
  | "notify_discord_webhook"
  | "remind_offsets"
  // Phase 8.2-8.3: the profile, and the last look at Discover
  | "profile_student"
  | "profile_country"
  | "profile_age"
  | "skills"
  | "discover_seen_at"
  // Phase 9.3: controls and two more channels
  | "quiet_hours"
  | "notify_routes"
  | "notify_ntfy"
  | "notify_webhook"
  | "notify_webhook_format"
  // Phase 9.2: "no" leaves your workspaces out of your calendar feed
  | "feed_workspaces";
/** GET /api/prefs. Secret keys (the Discord webhook) come back masked. */
export type Prefs = Record<string, { value: string | null; description: string }>;

// --- notifications and calendar feed (Phase 5) ----------------------------

export type Channel = "email" | "telegram" | "discord" | "ntfy" | "webhook";
export const CHANNELS: Channel[] = ["email", "telegram", "discord", "ntfy", "webhook"];
/** The pref that holds each channel's destination. */
export const CHANNEL_PREF: Record<Channel, PrefKey> = {
  email: "notify_email",
  telegram: "notify_telegram_chat",
  discord: "notify_discord_webhook",
  ntfy: "notify_ntfy",
  webhook: "notify_webhook",
};

/** Phase 9.3: the kinds of message that can be routed to chosen channels. */
export type RouteKind = "reminder" | "moved" | "digest" | "account";
export const ROUTE_KINDS: RouteKind[] = ["reminder", "moved", "digest", "account"];

export interface ChannelStatus {
  /** The user has set a destination. */
  configured: boolean;
  /** The server has what it needs to send (SMTP, bot token); always true for Discord. */
  available: boolean;
  /** Address or chat id; the Discord webhook is masked. */
  destination: string | null;
  /** Email on a hosted server: whether the address is confirmed. null where nothing needs confirming. */
  confirmation?: EmailConfirmation | null;
}

export type EmailConfirmation = "confirmed" | "pending" | "bounced" | "unconfirmed";

/** PUT /api/prefs/{key}. `confirmation`: for notify_email, what happened to the confirmation email. */
export interface PrefSet {
  key: string;
  value: string;
  description: string;
  confirmation?: string | null;
}

export interface NotifyStatus {
  channels: Record<Channel, ChannelStatus>;
  remind_offsets: string | null;
  last_pass_at: string | null;
  /** Phase 9.3: "22:00-07:00" in the user's timezone, or null. */
  quiet_hours?: string | null;
  /** Phase 9.3: the channels each kind goes to (every channel unless the user chose). */
  routes?: Partial<Record<RouteKind, Channel[]>>;
  webhook_format?: "json" | "slack";
}

/** Phase 9.3: a hackathon muted on one board, for the caller only. */
export interface MuteStatus {
  uid: string;
  workspace_id: number | null;
  muted: boolean;
}

/** POST /api/notify/test: {channel: "ok" | error message}. */
export interface NotifyTestResult {
  results: Partial<Record<Channel, string>> & Record<string, string>;
}

export interface Feed {
  url: string;
  webcal_url: string;
}

// --- account and admin (Phase 7) -------------------------------------------

export interface SessionInfo {
  id: number;
  created_at: string;
  last_seen_at: string;
  user_agent: string | null;
  /** The session this browser is using. */
  current: boolean;
}

export interface AdminUser {
  id: string;
  provider: string;
  login: string;
  name: string;
  created_at: string;
  last_login_at: string | null;
  disabled_at: string | null;
  is_admin: boolean;
  tracked: number;
  sessions: number;
}

export interface Invite {
  id: number;
  note: string;
  created_by: string;
  created_at: string;
  expires_at: string | null;
  used_by: string | null;
  used_at: string | null;
  status: "open" | "used" | "expired";
}

export interface InviteCreated {
  invite: Invite;
  /** Shown once: the server keeps only its hash. */
  code: string;
  url: string;
}

// --- discovery (Phase 8.3) --------------------------------------------------

export interface NotInterestedItem {
  uid: string;
  at: string;
  /** null once the listing is gone */
  hackathon: ListingOut | null;
}

/** POST /api/discover/seen */
export interface SeenOut {
  previous: string | null;
  seen_at: string;
}

// --- transport ------------------------------------------------------------

export class ApiError extends Error {
  constructor(
    public readonly status: number,
    public readonly detail: string,
  ) {
    super(detail || `HTTP ${status}`);
    this.name = "ApiError";
  }
  get isAuth(): boolean {
    return this.status === 401;
  }
}

export type QueryValue = string | number | boolean | null | undefined | Array<string | number>;
export type Query = Record<string, QueryValue>;

export function buildQuery(q?: Query): string {
  if (!q) return "";
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(q)) {
    if (v === undefined || v === null || v === "" || v === false) continue;
    if (Array.isArray(v)) v.forEach((x) => sp.append(k, String(x)));
    else sp.append(k, String(v));
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}

function detailOf(body: unknown, status: number): string {
  if (body && typeof body === "object" && "detail" in body) {
    const d = (body as { detail: unknown }).detail;
    if (typeof d === "string") return d;
    // FastAPI 422: [{loc, msg, type}, ...]
    if (Array.isArray(d))
      return d
        .map((e) => (e && typeof e === "object" && "msg" in e ? String((e as { msg: unknown }).msg) : String(e)))
        .join("; ");
  }
  return `Request failed (HTTP ${status})`;
}

export async function request<T>(method: string, path: string, opts: { query?: Query; body?: unknown } = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (method !== "GET" && method !== "HEAD") headers["X-Requested-With"] = "logr";
  if (opts.body !== undefined) headers["Content-Type"] = "application/json";
  const query = await withWorkspace(method, path, opts.query); // Phase 9.2: the board picked
  let res: Response;
  try {
    res = await fetch(`/api${path}${buildQuery(query)}`, {
      method,
      headers,
      credentials: "same-origin",
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
  } catch {
    throw new ApiError(0, "Can't reach the Logr server. Is `logr serve` running?");
  }
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  let body: unknown = null;
  if (text) {
    try {
      body = JSON.parse(text);
    } catch {
      body = null;
    }
  }
  if (!res.ok) throw new ApiError(res.status, detailOf(body, res.status));
  return body as T;
}

const enc = encodeURIComponent;

export const api = {
  me: () => request<Me>("GET", "/me"),
  logout: () => request<void>("POST", "/auth/logout"),
  loginUrl: (provider: string, next: string, invite?: string | null) =>
    `/api/auth/${enc(provider)}/login?next=${enc(next)}${invite ? `&invite=${enc(invite)}` : ""}`,
  logoutEverywhere: () => request<void>("POST", "/auth/logout-everywhere"),
  sessions: () => request<{ sessions: SessionInfo[] }>("GET", "/me/sessions"),
  endSession: (id: number) => request<void>("DELETE", `/me/sessions/${id}`),
  /** A download link (not fetched: the browser saves the file). */
  exportUrl: "/api/me/export",
  deleteAccount: () => request<void>("DELETE", "/me"),

  adminUsers: () => request<{ users: AdminUser[] }>("GET", "/admin/users"),
  setUserDisabled: (id: string, disabled: boolean) =>
    request<AdminUser>("POST", `/admin/users/${enc(id)}/${disabled ? "disable" : "enable"}`),
  invites: () => request<{ invites: Invite[] }>("GET", "/admin/invites"),
  createInvite: (note: string, days: number) => request<InviteCreated>("POST", "/admin/invites", { body: { note, days } }),
  deleteInvite: (id: number) => request<void>("DELETE", `/admin/invites/${id}`),

  hackathons: (q: Query) => request<HackathonList>("GET", "/hackathons", { query: q }),
  hackathon: (uid: string) => request<HackathonDetail>("GET", `/hackathons/${enc(uid)}`),
  calendar: (from: string, to: string, scope?: "tracked" | "all") =>
    request<{ events: CalendarEvent[] }>("GET", "/calendar", { query: { from, to, scope } }),
  syncStatus: () => request<SyncStatus>("GET", "/sync/status"),
  startSync: () => request<{ started: boolean }>("POST", "/sync"),

  tracked: (status?: Status[]) => request<TrackedOut[]>("GET", "/tracked", { query: { status } }),
  track: (uid: string, status?: Status) => request<TrackedOut>("POST", "/tracked", { body: status ? { uid, status } : { uid } }),
  updateTracked: (uid: string, body: { status?: Status; status_note?: string; repo_url?: string | null }) =>
    request<TrackedOut>("PATCH", `/tracked/${enc(uid)}`, { body }),
  untrack: (uid: string) => request<void>("DELETE", `/tracked/${enc(uid)}`),
  addNote: (uid: string, text: string) => request<TrackedOut>("POST", `/tracked/${enc(uid)}/notes`, { body: { text } }),
  addTeammate: (uid: string, name: string) => request<TrackedOut>("POST", `/tracked/${enc(uid)}/team`, { body: { name } }),
  // the name as a query parameter: any name works, "AC/DC" too (Phase 9.4)
  removeTeammate: (uid: string, name: string) => request<TrackedOut>("DELETE", `/tracked/${enc(uid)}/team`, { query: { name } }),
  addTodo: (uid: string, text: string, due_at?: string | null) =>
    request<TrackedOut>("POST", `/tracked/${enc(uid)}/todos`, { body: due_at ? { text, due_at } : { text } }),
  setTodoDone: (uid: string, id: number, done: boolean) =>
    request<TrackedOut>("PATCH", `/tracked/${enc(uid)}/todos/${id}`, { body: { done } }),
  deleteTodo: (uid: string, id: number) => request<TrackedOut>("DELETE", `/tracked/${enc(uid)}/todos/${id}`),
  // Phase 9.4: archive, the trash, links and outcome, editing notes and to-dos
  trackedArchived: () => request<TrackedOut[]>("GET", "/tracked", { query: { archived: "true" } }),
  trash: () => request<TrackedOut[]>("GET", "/tracked", { query: { trash: "true" } }),
  restore: (uid: string) => request<TrackedOut>("POST", `/tracked/${enc(uid)}/restore`),
  deleteForever: (uid: string) => request<void>("DELETE", `/tracked/${enc(uid)}`, { query: { forever: "true" } }),
  archiveFinished: () => request<{ archived: string[] }>("POST", "/tracked/archive-finished"),
  updateDepth: (uid: string, body: TrackedDepthPatch) => request<TrackedOut>("PATCH", `/tracked/${enc(uid)}`, { body }),
  editNote: (uid: string, id: number, text: string) =>
    request<TrackedOut>("PATCH", `/tracked/${enc(uid)}/notes/${id}`, { body: { text } }),
  deleteNote: (uid: string, id: number) => request<TrackedOut>("DELETE", `/tracked/${enc(uid)}/notes/${id}`),
  editTodo: (uid: string, id: number, body: { text?: string; due_at?: string | null }) =>
    request<TrackedOut>("PATCH", `/tracked/${enc(uid)}/todos/${id}`, { body }),
  // Phase 9.5: finished hackathons with outcome, links and team
  portfolio: () => request<{ items: PortfolioItem[] }>("GET", "/portfolio"),

  searches: () => request<SavedSearch[]>("GET", "/searches"),
  saveSearch: (name: string, filter: FilterDict, alert?: AlertLevel) =>
    request<SavedSearch>("PUT", `/searches/${enc(name)}`, { body: alert ? { filter, alert } : { filter } }),
  setSearchAlert: (name: string, alert: AlertLevel) =>
    request<SavedSearch>("PUT", `/searches/${enc(name)}/alert`, { body: { alert } }),
  deleteSearch: (name: string) => request<void>("DELETE", `/searches/${enc(name)}`),

  prefs: () => request<Prefs>("GET", "/prefs"),
  setPref: (key: PrefKey, value: string) => request<PrefSet>("PUT", `/prefs/${key}`, { body: { value } }),
  unsetPref: (key: PrefKey) => request<void>("DELETE", `/prefs/${key}`),

  notify: () => request<NotifyStatus>("GET", "/notify"),
  testNotify: () => request<NotifyTestResult>("POST", "/notify/test"),
  resendConfirmation: () => request<{ detail: string }>("POST", "/notify/email/resend"),
  /** The token from a confirmation email; works without a session. */
  confirmEmail: (token: string) => request<{ address: string }>("POST", "/email/confirm", { body: { token } }),
  // Phase 9.3: mutes (per board, for the caller only) and one-click unsubscribe (no session)
  muted: (uid: string, workspaceId?: number | null) =>
    request<MuteStatus>("GET", `/tracked/${enc(uid)}/mute`, { query: { workspace_id: workspaceId ?? undefined } }),
  setMuted: (uid: string, muted: boolean, workspaceId?: number | null) =>
    request<MuteStatus>(muted ? "PUT" : "DELETE", `/tracked/${enc(uid)}/mute`, { query: { workspace_id: workspaceId ?? undefined } }),
  unsubscribe: (token: string) => request<{ kind: RouteKind; done: boolean }>("POST", "/unsubscribe", { query: { token } }),
  /** Creates the feed token on first call, so only call it when the user asks. */
  feed: () => request<Feed>("GET", "/feed"),
  rotateFeed: () => request<Feed>("POST", "/feed/rotate"),

  // Phase 8.3
  notInterested: () => request<{ items: NotInterestedItem[] }>("GET", "/not-interested"),
  hide: (uid: string) => request<{ uid: string; at: string }>("POST", "/not-interested", { body: { uid } }),
  unhide: (uid: string) => request<void>("DELETE", `/not-interested/${enc(uid)}`),
  /** Records now as the user's last look at Discover; returns the one before. */
  markSeen: () => request<SeenOut>("POST", "/discover/seen"),
};

// --- hackathons added by hand and suggestions for everyone (Phase 8.4) -------

/** A hackathon as a person types it in (POST/PUT /api/hackathons, suggestions). */
export interface ListingIn {
  title: string;
  /** https:// only */
  url: string;
  organizer?: string | null;
  mode?: Mode;
  location?: string | null;
  prize?: string | null;
  themes?: string[];
  team_size_min?: number | null;
  team_size_max?: number | null;
  kind?: Kind | null;
  registration_opens_at?: string | null;
  registration_closes_at?: string | null;
  submission_deadline?: string | null;
  starts_at?: string | null;
  ends_at?: string | null;
}

export type SuggestionStatus = "pending" | "approved" | "rejected";

export interface Suggestion {
  id: number;
  listing: ListingIn;
  /** Show the suggester's login on the listing once approved. */
  credit: boolean;
  status: SuggestionStatus;
  created_at: string;
  reviewed_at: string | null;
  /** Why it was rejected or taken down. */
  reason: string | null;
  /** The public listing, once approved. */
  uid: string | null;
}

export interface Duplicate {
  uid: string;
  title: string;
  url: string;
  source: Source;
  why: "same link" | "same title and dates";
}

export interface AdminSuggestion extends Suggestion {
  user_id: string;
  login: string | null;
  reviewed_by: string | null;
  /** Public listings it may repeat (pending suggestions only). */
  duplicates: Duplicate[];
}

export const contributions = {
  add: (listing: ListingIn) => request<ListingOut>("POST", "/hackathons", { body: listing }),
  edit: (uid: string, listing: ListingIn) => request<ListingOut>("PUT", `/hackathons/${enc(uid)}`, { body: listing }),
  remove: (uid: string) => request<void>("DELETE", `/hackathons/${enc(uid)}`),
  /** A new hackathon (`listing`) or one you added by hand (`uid`). */
  suggest: (body: { listing?: ListingIn; uid?: string; credit: boolean }) => request<Suggestion>("POST", "/suggestions", { body }),
  mine: () => request<{ suggestions: Suggestion[] }>("GET", "/suggestions"),
  /** Take your name off a suggestion, and off its public listing once approved. */
  withdrawCredit: (id: number) => request<Suggestion>("DELETE", `/suggestions/${id}/credit`),
  // admins
  queue: (status: SuggestionStatus | "all" = "pending") =>
    request<{ suggestions: AdminSuggestion[] }>("GET", "/admin/suggestions", { query: { status } }),
  correct: (id: number, listing: ListingIn) => request<AdminSuggestion>("PUT", `/admin/suggestions/${id}`, { body: listing }),
  approve: (id: number) => request<AdminSuggestion>("POST", `/admin/suggestions/${id}/approve`),
  reject: (id: number, reason: string) => request<AdminSuggestion>("POST", `/admin/suggestions/${id}/reject`, { body: { reason } }),
  takeDown: (uid: string, reason: string) => request<void>("POST", `/admin/hackathons/${enc(uid)}/take-down`, { body: { reason } }),
};

// --- stats (Phase 9.5) ---------------------------------------------------------

export interface StatsMonth {
  /** "YYYY-MM" in the timezone the stats were counted in */
  month: string;
  entered: number;
  submitted: number;
  finished: number;
}

export interface StatsPlacement {
  uid: string;
  /** null when the listing is gone, or isn't one you may see */
  title: string | null;
  status: string;
  placement: string | null;
  prize_won: string | null;
  payout_status: "pending" | "paid" | null;
  results_at: string | null;
}

export interface StatsOut {
  scope: "user" | "workspace";
  workspace_id: number | null;
  tz: string;
  total: number;
  /** Every status in pipeline order (zeros too), then any other stored. */
  by_status: { status: string; count: number }[];
  entered: number;
  submitted: number;
  finished: number;
  /** submitted / entered; null when nothing was entered */
  submission_rate: number | null;
  wins: number;
  /** oldest first, ending with this month */
  months: StatsMonth[];
  /** wins and recorded outcomes, latest results first */
  placements: StatsPlacement[];
  prizes: {
    totals: { currency: string; amount: number }[];
    approx_usd: number | null;
    unparsed: number;
    pending: number;
    paid: number;
  };
  sources: { name: string; count: number }[];
  themes: { name: string; count: number }[];
}

export const stats = {
  /** The board picked in the switcher unless `workspace_id` says which. */
  get: (q: { workspace_id?: number | null; months?: number; tz?: string }) =>
    request<StatsOut>("GET", "/stats", { query: q }),
};
// --- shared workspaces (Phase 9.2) --------------------------------------------

/** Session storage key of the board the dashboard shows (a workspace id). */
export const WORKSPACE_KEY = "logr_ws";

/** The workspace picked in the switcher, or null for your own board. */
export function currentWorkspaceId(): number | null {
  try {
    const v = Number(sessionStorage.getItem(WORKSPACE_KEY));
    return Number.isInteger(v) && v > 0 ? v : null;
  } catch {
    return null;
  }
}

export function setCurrentWorkspaceId(id: number | null) {
  try {
    if (id) sessionStorage.setItem(WORKSPACE_KEY, String(id));
    else sessionStorage.removeItem(WORKSPACE_KEY);
  } catch {
    /* private mode: the choice lasts this page */
  }
  checked = Promise.resolve(id); // picked from your own list (or a join): no need to ask again
}

let checked: Promise<number | null> | null = null;

/** The stored board, checked once per page load against your workspaces, so a
 * page never asks for the board of a workspace you've left or were removed
 * from (it shows your own instead). Once checked, a later refusal is the
 * server's 404, as it should be. */
function checkedWorkspace(): Promise<number | null> {
  const id = currentWorkspaceId();
  if (!id) return Promise.resolve(null);
  checked ??= fetch("/api/workspaces", { headers: { Accept: "application/json" }, credentials: "same-origin" })
    .then((r) => (r.ok ? (r.json() as Promise<Workspaces>) : null))
    .then((j) => {
      if (j?.workspaces.some((w) => w.id === id)) return id;
      setCurrentWorkspaceId(null);
      return null;
    })
    .catch(() => id); // unreachable server: the request itself says so
  return checked;
}

/** Reads that show the picked board: listings (what it tracks), the calendar,
 * and Phase 9.5's stats and portfolio. */
const BOARD_READS = ["/hackathons", "/calendar", "/stats", "/portfolio"];

/** Tracking requests, and reading listings, the calendar, stats and the
 * portfolio, go to the picked workspace's board (`?workspace_id=`); everything
 * else is per user. A query that names `workspace_id` itself (even as
 * undefined: your own board) keeps it. Exported for the offline copy
 * (lib/offline.ts), which must ask for the same board. */
export async function withWorkspace(method: string, path: string, query?: Query): Promise<Query | undefined> {
  if (query && "workspace_id" in query) return query;
  const read = method === "GET" && BOARD_READS.some((p) => path === p || path.startsWith(p + "/"));
  if (!read && !path.startsWith("/tracked")) return query;
  const id = await checkedWorkspace();
  return id ? { ...query, workspace_id: id } : query;
}

export type WorkspaceRole = "owner" | "editor" | "viewer";
export type MemberRole = "editor" | "viewer";

/** A note with who wrote it (Phase 9.2's name for Phase 9.4's `NoteOut`). */
export type NoteEntry = NoteOut;

export interface Workspace {
  id: number;
  name: string;
  /** Yours */
  role: WorkspaceRole;
  members: number;
  created_at: string;
}

export interface Workspaces {
  /** false: this server has workspaces off */
  enabled: boolean;
  workspaces: Workspace[];
}

/** A member's public profile: never an email address. */
export interface Member {
  user_id: string;
  role: WorkspaceRole;
  joined_at: string;
  /** A GitHub user name; null for Google accounts. */
  login: string | null;
  name: string | null;
  avatar_url: string | null;
}

export type WsInviteStatus = "open" | "used" | "expired" | "revoked";

export interface WsInvite {
  id: number;
  role: MemberRole;
  created_by: string;
  created_at: string;
  expires_at: string | null;
  /** null: anyone with the link */
  max_uses: number | null;
  uses: number;
  /** The address an email invite went to, until it's used, revoked or expired. */
  email: string | null;
  status: WsInviteStatus;
}

export interface WsInviteCreated {
  invite: WsInvite;
  /** Shown once: the server keeps only its hash. */
  token: string;
  url: string;
  emailed: boolean;
}

export interface InvitePreview {
  workspace_id: number;
  workspace_name: string;
  role: MemberRole;
  invited_by: string;
  expires_at: string | null;
  /** You're in it already. */
  member: boolean;
}

export type WsEventKind =
  | "tracked"
  | "untracked"
  | "status"
  | "note"
  | "todo_done"
  | "joined"
  | "left"
  | "removed"
  | "role"
  | "owner"
  | "moved_in"
  // Phase 9.4's housekeeping on a workspace's board
  | "restored"
  | "deleted"
  | "archived"
  | "unarchived"
  | string;

export interface WsEvent {
  id: number;
  uid: string | null;
  actor_id: string;
  kind: WsEventKind;
  detail: string | null;
  at: string;
}

const wsPath = (id: number) => `/workspaces/${id}`;
const noScope = { workspace_id: undefined };

export const workspacesApi = {
  list: () => request<Workspaces>("GET", "/workspaces"),
  create: (name: string) => request<Workspace>("POST", "/workspaces", { body: { name } }),
  get: (id: number) => request<Workspace>("GET", wsPath(id)),
  rename: (id: number, name: string) => request<Workspace>("PATCH", wsPath(id), { body: { name } }),
  remove: (id: number) => request<void>("DELETE", wsPath(id)),
  members: (id: number) => request<{ members: Member[] }>("GET", `${wsPath(id)}/members`),
  setRole: (id: number, userId: string, role: MemberRole) =>
    request<Member>("PATCH", `${wsPath(id)}/members/${enc(userId)}`, { body: { role } }),
  removeMember: (id: number, userId: string) => request<void>("DELETE", `${wsPath(id)}/members/${enc(userId)}`),
  leave: (id: number) => request<void>("POST", `${wsPath(id)}/leave`),
  transfer: (id: number, userId: string) => request<Workspace>("POST", `${wsPath(id)}/transfer`, { body: { user_id: userId } }),
  invites: (id: number) => request<{ invites: WsInvite[] }>("GET", `${wsPath(id)}/invites`),
  invite: (id: number, body: { role: MemberRole; max_uses: number | null; email?: string }) =>
    request<WsInviteCreated>("POST", `${wsPath(id)}/invites`, { body }),
  revokeInvite: (id: number, inviteId: number) => request<void>("DELETE", `${wsPath(id)}/invites/${inviteId}`),
  /** From your own board onto the workspace's, with its notes, to-dos and history. */
  move: (id: number, uid: string) => request<TrackedOut>("POST", `${wsPath(id)}/move`, { body: { uid } }),
  events: (id: number, q: { uid?: string; limit?: number; before?: number } = {}) =>
    request<{ events: WsEvent[] }>("GET", `${wsPath(id)}/events`, { query: q }),
  preview: (token: string) => request<InvitePreview>("GET", `/invites/${enc(token)}`),
  accept: (token: string) => request<Workspace>("POST", `/invites/${enc(token)}/accept`),
  /** Assign a to-do on the current board (null: nobody). */
  assign: (uid: string, itemId: number, assigneeId: string | null) =>
    request<TrackedOut>("PUT", `/tracked/${enc(uid)}/todos/${itemId}/assignee`, { body: { assignee_id: assigneeId } }),
  /** Your own board, whichever workspace is picked. */
  myBoard: () => request<TrackedOut[]>("GET", "/tracked", { query: noScope }),
};

// ===== Phase 10.1-10.2 (p10b): hackathons read from text or a link ===========================

export type Confidence = "high" | "medium" | "low";

/** How far to trust one value of a draft. */
export interface DraftField {
  confidence: Confidence;
  /** The words of the text it was read from (shortened). */
  evidence: string | null;
  /** false: the quote isn't in the text; null: Logr's own value (the page's address). */
  evidence_found: boolean | null;
  /** A date without a time, or in a zone the text doesn't state. */
  approximate: boolean;
  /** A date: the zone it was read in. */
  tz: string | null;
}

export type DraftStatus = "pending" | "saved" | "discarded";

/** POST /api/ingest, GET /api/ingest/drafts/{id}: what an extraction proposes. */
export interface IngestDraft {
  id: number;
  created_at: string;
  source_kind: "text" | "url" | "email" | "extension";
  source_url: string | null;
  status: DraftStatus;
  saved_uid: string | null;
  is_hackathon: boolean;
  reason: string | null;
  /** Within what POST /api/hackathons takes; title and url may be missing. */
  values: Omit<ListingIn, "title" | "url"> & { title: string | null; url: string | null };
  fields: Record<string, DraftField>;
  /** Read from the text, shown, not saved. */
  hints: { eligibility: string | null; entry_fee: string | null };
  warnings: string[];
  truncated: boolean;
}

export interface IngestSaved {
  draft: IngestDraft;
  hackathon: ListingOut;
  suggestion: Suggestion | null;
  tracked: TrackedOut | null;
}

export const ingestApi = {
  /** Exactly one of text or url. 403 without a confirmed email; 429/503 at the daily cap or budget. */
  read: (body: { text?: string; url?: string; tz?: string }) => request<IngestDraft>("POST", "/ingest", { body }),
  /** One of your drafts (the link in a notice or from the browser extension opens it). */
  get: (id: number) => request<IngestDraft>("GET", `/ingest/drafts/${id}`),
  drafts: (status?: DraftStatus) => request<{ drafts: IngestDraft[] }>("GET", "/ingest/drafts", { query: { status } }),
  /** The confirmation: saved as a hackathon added by hand. `workspaceId` with `track`: on that board. */
  save: (
    id: number,
    body: { listing: Partial<ListingIn>; override_not_hackathon?: boolean; suggest?: boolean; credit?: boolean; track?: boolean },
    workspaceId?: number | null,
  ) => request<IngestSaved>("POST", `/ingest/drafts/${id}/save`, { body, query: { workspace_id: workspaceId ?? undefined } }),
  discard: (id: number) => request<void>("DELETE", `/ingest/drafts/${id}`),
};
// ===== end of Phase 10.1-10.2 (p10b) =========================================================


// --- Phase 10.1 (a): the AI provider that reads hackathons from text (admins) ---

export interface LLMStatus {
  configured: boolean;
  /** Never the API key: api_key is "set" or "not set". */
  settings: {
    provider: "openrouter" | "nim" | "custom";
    base_url: string;
    host: string | null;
    model: string;
    fallback_model: string | null;
    json_mode: string;
    api_key: string;
    budget_usd: number;
    user_daily: number;
    max_input_tokens: number;
    max_output_tokens: number;
    price_in_per_m: number | null;
    price_out_per_m: number | null;
    cost_from_response: boolean;
  } | null;
  month: { start: string; spent_usd: number; budget_usd: number | null; paused: boolean; stopped_this_month: boolean };
  days: {
    day: string;
    requests: number;
    cached: number;
    failed: number;
    input_tokens: number;
    output_tokens: number;
    cost_usd: number;
  }[];
  models: { model: string; requests: number; cost_usd: number }[];
  formats: { base_url: string; model: string; json_mode: string; recorded_at: string }[];
}

export const llmAdminApi = {
  status: () => request<LLMStatus>("GET", "/admin/llm"),
};

// --- personal access tokens and the forwarding address (Phase 10.2) -----------

export interface ApiToken {
  id: number;
  name: string;
  /** Its first characters, to tell your tokens apart. */
  prefix: string;
  created_at: string;
  last_used_at: string | null;
  expires_at: string | null;
  expired: boolean;
}

export interface ApiTokenCreated {
  /** Shown once: the server keeps only its hash. */
  token: string;
  api_token: ApiToken;
}

export interface Mailbox {
  /** This server reads forwarded email. */
  available: boolean;
  /** null: turned off */
  address: string | null;
  created_at: string | null;
  /** Mail to the address must come from one of these (your confirmed addresses). */
  senders: string[];
}

export const inputsApi = {
  tokens: () => request<{ tokens: ApiToken[] }>("GET", "/tokens"),
  createToken: (name: string, expires_days: number | null) =>
    request<ApiTokenCreated>("POST", "/tokens", { body: { name, expires_days } }),
  revokeToken: (id: number) => request<void>("DELETE", `/tokens/${id}`),
  mailbox: () => request<Mailbox>("GET", "/mailbox"),
  mailboxOn: () => request<Mailbox>("POST", "/mailbox"),
  mailboxRotate: () => request<Mailbox>("POST", "/mailbox/rotate"),
  mailboxOff: () => request<void>("DELETE", "/mailbox"),
};
