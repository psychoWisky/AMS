// AMS access/refresh token refresh logic, kept free of axios/React so scripts/check-ams-refresh.mjs can execute it.
//
// The backend rotates the refresh token on every /auth/refresh (the old one is revoked), so BOTH tokens of the response must be
// persisted — saving only the access token makes the second refresh fail and signs the user out. Refreshes are single-flight:
// concurrent 401s share one refresh call (two parallel calls with the same refresh token would make the loser fail and log the
// user out), and a request whose 401 came from an access token that has already been replaced simply retries with the new one.
// This module touches only the AMS storage key; the SAP portals have their own, separate clients and stores.

export type AmsTokens = { access_token: string | null; refresh_token: string | null };
export type AmsRefreshResponse = { access_token: string; refresh_token?: string | null };

export type KeyValueStorage = {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
};

export const AMS_STORAGE_KEY = "ams-auth";
// Fired on `window` after tokens are rotated so the in-memory zustand store follows storage (otherwise its next persisted
// write — e.g. `setUser` after a profile edit — would overwrite the rotated tokens with stale ones).
export const AMS_TOKENS_ROTATED_EVENT = "ams-tokens-rotated";

export function readAmsTokens(storage: KeyValueStorage): AmsTokens {
  try {
    const raw = storage.getItem(AMS_STORAGE_KEY);
    if (!raw) return { access_token: null, refresh_token: null };
    const parsed = JSON.parse(raw);
    // Zustand persist wraps state: { state: { access_token, ... }, version: 0 }
    const state = parsed?.state ?? parsed;
    return { access_token: state?.access_token ?? null, refresh_token: state?.refresh_token ?? null };
  } catch {
    return { access_token: null, refresh_token: null };
  }
}

export function saveAmsTokens(storage: KeyValueStorage, access_token: string, refresh_token?: string | null): void {
  try {
    const raw = storage.getItem(AMS_STORAGE_KEY);
    if (!raw) return; // signed out meanwhile — never resurrect a session
    const parsed = JSON.parse(raw);
    const target = parsed?.state ?? parsed;
    target.access_token = access_token;
    if (refresh_token) target.refresh_token = refresh_token;
    storage.setItem(AMS_STORAGE_KEY, JSON.stringify(parsed));
  } catch { /* storage unavailable — the request simply retries with the in-memory token */ }
}

export type AmsRefresherDeps = {
  storage: KeyValueStorage;
  /** POST /auth/refresh with the given refresh token (a bare client: no interceptors, so a failing refresh cannot recurse). */
  call: (refresh_token: string) => Promise<AmsRefreshResponse>;
  /** Refresh failed or there is nothing to refresh with: drop the session and go to the login page. */
  onExpired: () => void;
  /** Tokens were rotated and persisted. */
  onRotated?: (tokens: { access_token: string; refresh_token: string | null }) => void;
};

export function createAmsRefresher(deps: AmsRefresherDeps) {
  let inFlight: Promise<string | null> | null = null;

  async function doRefresh(): Promise<string | null> {
    const { refresh_token } = readAmsTokens(deps.storage);
    if (!refresh_token) return null;
    try {
      const data = await deps.call(refresh_token);
      saveAmsTokens(deps.storage, data.access_token, data.refresh_token);
      deps.onRotated?.({ access_token: data.access_token, refresh_token: data.refresh_token ?? refresh_token });
      return data.access_token;
    } catch {
      deps.onExpired();
      return null;
    }
  }

  /**
   * Called after a 401. `sentAccessToken` is the access token the failed request carried. Returns the access token to retry
   * with, or null when the session is gone (the caller then rejects with the original error).
   */
  async function recover(sentAccessToken: string | null): Promise<string | null> {
    const current = readAmsTokens(deps.storage);
    // Another request already rotated the tokens while this one was in flight: retry with the new access token.
    if (current.access_token && sentAccessToken && current.access_token !== sentAccessToken) return current.access_token;
    if (!current.refresh_token) return null;
    if (!inFlight) inFlight = doRefresh().finally(() => { inFlight = null; });
    return inFlight;
  }

  return { recover };
}
