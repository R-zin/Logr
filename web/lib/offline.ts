// The offline copy of "My hackathons" (Phase 9.5), as the pages see it. The
// service worker (sw/sw.js) keeps the signed-in user's GET /api/tracked answers
// in Cache Storage and serves them when the network fails, marked with
// X-Logr-Saved-At; nothing else from the API is kept.
import { ApiError, buildQuery, withWorkspace, type Query, type TrackedOut } from "./api";

/** Cache Storage names holding someone's data (the worker's own files are not). */
const DATA_CACHES = ["logr-tracked-", "logr-meta-"];
export const SAVED_AT = "X-Logr-Saved-At";

/** Delete the offline copy of every user's list. Called on sign-out, sign-out
 *  everywhere and account deletion, before leaving the page, so the copy never
 *  outlives the session even if the worker isn't running. */
export async function clearOfflineData(): Promise<void> {
  if (typeof caches === "undefined") return;
  try {
    for (const name of await caches.keys()) {
      if (DATA_CACHES.some((p) => name.startsWith(p))) await caches.delete(name);
    }
  } catch {
    /* storage unavailable (private mode): nothing was kept */
  }
}

/** Delete the kept copies of workspace boards other than `ids` (your
 *  workspaces, as the server just listed them). The worker deletes a board's
 *  copy when the server refuses that board, but once you have left a
 *  workspace, were removed or it was deleted, the dashboard stops asking for
 *  it (lib/api.ts falls back to your own board): its copy goes here instead. */
export async function forgetOtherBoards(ids: number[]): Promise<void> {
  if (typeof caches === "undefined") return;
  try {
    for (const name of await caches.keys()) {
      if (!name.startsWith("logr-tracked-")) continue;
      const cache = await caches.open(name);
      for (const req of await cache.keys()) {
        const ws = Number(new URL(req.url).searchParams.get("workspace_id"));
        if (ws && !ids.includes(ws)) await cache.delete(req);
      }
    }
  } catch {
    /* storage unavailable (private mode): nothing was kept */
  }
}

/** GET /api/tracked, saying whether the answer is the offline copy: `savedAt`
 *  is when that copy was saved, null for a live answer. The board is the one
 *  picked in the switcher, as for every other tracking request (Phase 9.2):
 *  each board's copy is kept under its own address. */
export async function loadTracked(query?: Query): Promise<{ items: TrackedOut[]; savedAt: string | null }> {
  const q = await withWorkspace("GET", "/tracked", query);
  let res: Response;
  try {
    res = await fetch(`/api/tracked${buildQuery(q)}`, { headers: { Accept: "application/json" }, credentials: "same-origin" });
  } catch {
    throw new ApiError(0, "Can't reach the Logr server, and there's no copy of your list saved on this device yet.");
  }
  if (!res.ok) {
    const body = (await res.json().catch(() => null)) as { detail?: unknown } | null;
    throw new ApiError(res.status, typeof body?.detail === "string" ? body.detail : `Request failed (HTTP ${res.status})`);
  }
  return { items: (await res.json()) as TrackedOut[], savedAt: res.headers.get(SAVED_AT) };
}
