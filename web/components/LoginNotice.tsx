"use client";

import { useSession, type LoginRefusal } from "@/lib/session";
import { IconX } from "./icons";
import { SignInButtons } from "./ui";

const MESSAGES: Record<LoginRefusal, string> = {
  invite_required: "This Logr server is invite-only. Ask its admin for an invite link, open it, then sign in.",
  invite_invalid: "That invite link has been used, has expired or isn't valid. Ask the admin for a new one.",
  not_allowed: "Your account isn't on this server's list of allowed accounts.",
  signup_closed: "This server isn't taking new accounts right now.",
  account_disabled: "This account has been disabled. Contact the server's admin.",
};

/** Why a sign-in was refused (the server sent the browser back with
 * ?login_error=), or a welcome for someone who opened an invite link. */
export function LoginNotice() {
  const { me, invite, loginError, dismissLoginError } = useSession();
  if (!loginError && invite && me && !me.user && me.signup === "invite")
    return (
      <div role="status" className="card mb-6 px-5 py-4">
        <p className="text-sm">
          <span className="font-medium">You&apos;ve been invited to this Logr server.</span> Sign in to create your account.
        </p>
        <div className="mt-3">
          <SignInButtons />
        </div>
      </div>
    );
  if (!loginError) return null;
  return (
    <div role="alert" className="mb-6 flex items-start gap-3 rounded-xl border border-warm/30 bg-warm-soft px-4 py-3 text-sm text-ink">
      <p className="flex-1">
        <span className="font-medium">Couldn&apos;t sign you in.</span>{" "}
        {MESSAGES[loginError] ?? "The sign-in was refused."}
      </p>
      <button type="button" className="btn-ghost -m-1 p-1" onClick={dismissLoginError}>
        <IconX width={16} height={16} />
        <span className="sr-only">Dismiss</span>
      </button>
    </div>
  );
}
