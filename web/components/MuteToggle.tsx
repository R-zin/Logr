"use client";

import { useEffect, useState } from "react";
import { api } from "@/lib/api";
import { IconBell } from "./icons";
import { cx } from "./ui";

/** Phase 9.3: mute one tracked hackathon (on one board) for yourself: no
 * reminders, moved-date alerts or calendar alarms about it. Others on a
 * workspace board still get theirs. */
export function MuteToggle({ uid, workspaceId, className }: { uid: string; workspaceId?: number | null; className?: string }) {
  const [muted, setMuted] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    api
      .muted(uid, workspaceId)
      .then((m) => live && setMuted(m.muted))
      .catch(() => live && setMuted(null)); // not tracked there (yet): no toggle
    return () => {
      live = false;
    };
  }, [uid, workspaceId]);

  if (muted === null) return null;

  const toggle = async () => {
    setBusy(true);
    setError(null);
    try {
      setMuted((await api.setMuted(uid, !muted, workspaceId)).muted);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Couldn't change it");
    } finally {
      setBusy(false);
    }
  };

  return (
    <span className={cx("flex items-center gap-2", className)}>
      <button
        type="button"
        className={cx("btn-ghost btn-sm", muted ? "text-warm" : "text-muted")}
        aria-pressed={muted}
        disabled={busy}
        onClick={toggle}
        title={muted ? "You get no reminders about this hackathon. Click to get them again." : "Stop reminders about this hackathon, for you only"}
      >
        <IconBell width={14} height={14} />
        {muted ? "Muted" : "Mute reminders"}
      </button>
      {error && (
        <span role="alert" className="text-xs text-warm">
          {error}
        </span>
      )}
    </span>
  );
}
