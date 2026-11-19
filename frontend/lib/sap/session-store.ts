import { create } from "zustand";
import { persist, createJSONStorage, type StateStorage } from "zustand/middleware";
import type { SapPortal, SapUser } from "./session-logic";

// SAP Phase 1 — one authentication store PER PORTAL, each with its own storage key. Neither is the AMS store
// (`stores/auth.store.ts`, key `ams-auth`) and neither reads or writes it: tokens, user data and roles of the AMS portal, the
// SAP Administrator portal and the SAP Student portal never share state.

export interface SapSessionState {
  user: SapUser | null;
  access_token: string | null;
  refresh_token: string | null;
  setAuth: (user: SapUser, access_token: string, refresh_token: string) => void;
  setUser: (user: SapUser) => void;
  markPasswordChangeRequired: () => void;
  clearAuth: () => void;
}

export function createSapSessionStore(portal: SapPortal, storageKey: string, storage?: StateStorage) {
  return create<SapSessionState>()(
    persist(
      (set) => ({
        user: null,
        access_token: null,
        refresh_token: null,
        setAuth: (user, access_token, refresh_token) => set({ user, access_token, refresh_token }),
        setUser: (user) => set({ user }),
        markPasswordChangeRequired: () => set((s) => (s.user ? { user: { ...s.user, must_change_password: true } } : s)),
        clearAuth: () => set({ user: null, access_token: null, refresh_token: null }),
      }),
      {
        name: storageKey,
        storage: createJSONStorage(() => storage ?? localStorage),
        // Never rehydrate a session that belongs to the other portal (e.g. a hand-edited storage value).
        merge: (persisted, current) => {
          const p = persisted as Partial<SapSessionState> | undefined;
          if (!p || !p.user || p.user.portal !== portal) return current;
          return { ...current, user: p.user, access_token: p.access_token ?? null, refresh_token: p.refresh_token ?? null };
        },
      }
    )
  );
}

export type SapSessionStore = ReturnType<typeof createSapSessionStore>;
