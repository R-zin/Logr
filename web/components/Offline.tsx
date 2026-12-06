"use client";

import { useEffect } from "react";
import { formatShort, relative } from "@/lib/time";

/** Registers the service worker (sw/sw.js, built to /sw.js) in production
 *  builds, where the browser has service workers (HTTPS or localhost). */
export function ServiceWorkerRegistration() {
  useEffect(() => {
    if (process.env.NODE_ENV !== "production" || !("serviceWorker" in navigator)) return;
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(() => {
      /* no worker (an old build, or storage turned off): the dashboard works online */
    });
  }, []);
  return null;
}

/** Shown above a list read from the offline copy. */
export function OfflineBanner({ savedAt, tz, onRetry }: { savedAt: string; tz: string; onRetry?: () => void }) {
  return (
    <div role="status" className="mb-6 flex flex-wrap items-center gap-x-3 gap-y-2 rounded-lg border border-line bg-sunken px-4 py-3 text-sm">
      <span>
        <strong className="font-semibold">Offline</strong> — last updated{" "}
        <time dateTime={savedAt}>{formatShort(savedAt, tz)}</time> ({relative(savedAt)}). Changes can&apos;t be saved until
        you&apos;re back online.
      </span>
      {onRetry && (
        <button type="button" className="btn-secondary btn-sm ml-auto" onClick={onRetry}>
          Try again
        </button>
      )}
    </div>
  );
}
