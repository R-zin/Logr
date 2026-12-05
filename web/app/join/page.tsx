"use client";

// Phase 9.2: joining a workspace from an invite link, /join/#TOKEN. The token
// is in the fragment, so it never reaches the server's logs; it is kept in
// session storage while you sign in, and dropped once you join.

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { EmptyState, InlineError, PageHeader, SignInButtons, Skeleton, useDocTitle } from "@/components/ui";
import { ApiError, workspacesApi, type InvitePreview } from "@/lib/api";
import { useSession } from "@/lib/session";
import { formatShort } from "@/lib/time";
import { useWorkspace } from "@/lib/workspace";

const JOIN_KEY = "logr_join";

function takeToken(): string | null {
  try {
    const hash = window.location.hash.slice(1).trim();
    if (hash) {
      sessionStorage.setItem(JOIN_KEY, hash);
      window.history.replaceState(window.history.state, "", window.location.pathname);
      return hash;
    }
    return sessionStorage.getItem(JOIN_KEY);
  } catch {
    return window.location.hash.slice(1).trim() || null;
  }
}

function forget() {
  try {
    sessionStorage.removeItem(JOIN_KEY);
  } catch {
    /* nothing kept */
  }
}

export default function Page() {
  useDocTitle("Join a workspace");
  const { me, loading, tz } = useSession();
  const ws = useWorkspace();
  const router = useRouter();
  const [token, setToken] = useState<string | null | undefined>(undefined);
  const [preview, setPreview] = useState<InvitePreview | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => setToken(takeToken()), []);

  useEffect(() => {
    if (!token || !me?.user) return;
    workspacesApi
      .preview(token)
      .then(setPreview)
      .catch((e) => setError(e));
  }, [token, me]);

  const invalid = error instanceof ApiError && error.status === 404;
  if (token === undefined || loading) return <Skeleton className="h-40 w-full" />;
  if (!token || invalid) {
    if (invalid) forget();
    return (
      <EmptyState title="This invite link doesn't work" action={<Link href="/" className="btn-secondary">Go to Logr</Link>}>
        It is unknown, used up, expired or revoked. Ask whoever sent it for a new one.
      </EmptyState>
    );
  }
  if (!me?.user)
    return (
      <div className="card mx-auto max-w-lg px-6 py-10 text-center">
        <h1 className="text-lg font-semibold">Sign in to join a workspace</h1>
        <p className="mx-auto mt-2 max-w-sm text-sm text-muted">Someone invited you to a shared board on Logr. Sign in, and you&apos;ll come back here to join.</p>
        <div className="mt-6 flex justify-center">
          <SignInButtons />
        </div>
      </div>
    );
  if (!preview) return error ? <InlineError error={error} /> : <Skeleton className="h-40 w-full" />;

  const open = () => {
    forget();
    ws.select(preview.workspace_id);
    router.push("/mine/");
  };
  return (
    <div className="mx-auto max-w-lg">
      <PageHeader title={`Join “${preview.workspace_name}”`} />
      <div className="card space-y-4 px-6 py-6">
        {preview.member ? (
          <p className="text-sm">You&apos;re already a member of this workspace.</p>
        ) : (
          <p className="text-sm">
            <strong>{preview.invited_by}</strong> invited you to join as {preview.role === "editor" ? "an editor" : "a viewer"}
            {preview.role === "editor" ? ": you can change statuses, notes and to-dos on its board." : ": you can see its board."} The
            invite works until {formatShort(preview.expires_at, tz)}.
          </p>
        )}
        {!preview.member && (
          <p className="text-xs text-muted">
            Its members will see your name and profile picture (and your GitHub user name), never your email address.
          </p>
        )}
        <InlineError error={error} />
        <div className="flex gap-2">
          {preview.member ? (
            <button type="button" className="btn-primary" onClick={open}>
              Open its board
            </button>
          ) : (
            <button
              type="button"
              className="btn-primary"
              disabled={busy}
              onClick={async () => {
                setBusy(true);
                setError(null);
                try {
                  await workspacesApi.accept(token);
                  await ws.reload();
                  open();
                } catch (e) {
                  setError(e);
                } finally {
                  setBusy(false);
                }
              }}
            >
              Join
            </button>
          )}
          <Link href="/" className="btn-ghost">
            Not now
          </Link>
        </div>
      </div>
    </div>
  );
}
