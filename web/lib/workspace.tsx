"use client";

// Phase 9.2: which board the dashboard shows. Your own, or a shared
// workspace's: the choice is kept in session storage (this tab only) and every
// tracking request carries it (`currentWorkspaceId` in lib/api.ts). Changing it
// remounts the page, so everything on screen is fetched again for that board.

import { createContext, Fragment, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import { currentWorkspaceId, setCurrentWorkspaceId, workspacesApi, type Member, type Workspace } from "./api";
import { forgetOtherBoards } from "./offline";
import { useSession } from "./session";

interface WorkspaceValue {
  /** The server has workspaces on and you're signed in. */
  enabled: boolean;
  /** Your workspaces; null until loaded. */
  list: Workspace[] | null;
  /** The workspace whose board is shown; null: your own. */
  current: Workspace | null;
  /** Its members (public profiles), once loaded. */
  members: Member[];
  member: (userId: string | null | undefined) => Member | undefined;
  /** You may change the board shown: your own, or an editor or owner of the workspace. */
  canEdit: boolean;
  select: (id: number | null) => void;
  reload: () => Promise<void>;
}

const Ctx = createContext<WorkspaceValue | null>(null);

export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const { me } = useSession();
  const [list, setList] = useState<Workspace[] | null>(null);
  const [enabled, setEnabled] = useState(false);
  const [currentId, setCurrentId] = useState<number | null>(null);
  const [members, setMembers] = useState<Member[]>([]);
  const [epoch, setEpoch] = useState(0);

  const select = useCallback((id: number | null) => {
    setCurrentWorkspaceId(id);
    setCurrentId(id);
    setMembers([]);
    setEpoch((e) => e + 1); // remount the page: it fetches again for this board
  }, []);

  const reload = useCallback(async () => {
    try {
      const r = await workspacesApi.list();
      setEnabled(r.enabled);
      setList(r.workspaces);
      void forgetOtherBoards(r.workspaces.map((w) => w.id)); // Phase 9.5: no offline copy of a board you left
      const id = currentWorkspaceId();
      if (id && !r.workspaces.some((w) => w.id === id)) select(null); // removed, left or deleted
      else setCurrentId(id);
    } catch {
      setEnabled(false);
      setList([]);
    }
  }, [select]);

  useEffect(() => {
    if (!me) return;
    if (me.user) void reload();
    else if (currentWorkspaceId()) select(null); // signed out: back to the public view
  }, [me, reload, select]);

  useEffect(() => {
    if (!currentId) return;
    let live = true;
    workspacesApi
      .members(currentId)
      .then((r) => live && setMembers(r.members))
      .catch(() => live && setMembers([]));
    return () => {
      live = false;
    };
  }, [currentId, epoch]);

  const value = useMemo<WorkspaceValue>(() => {
    const current = list?.find((w) => w.id === currentId) ?? null;
    return {
      enabled: enabled && !!me?.user,
      list,
      current,
      members,
      member: (id) => (id ? members.find((m) => m.user_id === id) : undefined),
      canEdit: !current || current.role !== "viewer",
      select,
      reload,
    };
  }, [enabled, me, list, currentId, members, select, reload]);

  return (
    <Ctx.Provider value={value}>
      <Fragment key={epoch}>{children}</Fragment>
    </Ctx.Provider>
  );
}

export function useWorkspace(): WorkspaceValue {
  const v = useContext(Ctx);
  if (!v) throw new Error("useWorkspace outside WorkspaceProvider");
  return v;
}

/** How a member is shown: never an email address (the server leaves those out). */
export function memberName(m: Member | undefined, fallback = "A former member"): string {
  if (!m) return fallback;
  return m.name || (m.login ? `@${m.login}` : "A member");
}
