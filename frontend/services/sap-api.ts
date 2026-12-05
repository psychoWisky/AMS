import axios, { type AxiosError, type InternalAxiosRequestConfig } from "axios";
import { isPasswordChangeRequired, isSapAuthEntry, SAP_PATHS, type SapPortal, type SapUser } from "@/lib/sap/session-logic";
import type { SapSessionStore } from "@/lib/sap/session-store";
import { useSapAdminStore } from "@/stores/sap-admin.store";
import { useSapFinanceStore } from "@/stores/sap-finance.store";
import { useSapStudentStore } from "@/stores/sap-student.store";

// SAP Phase 1 — one axios client PER PORTAL. Each reads its tokens only from its own store, refreshes only through
// `/sap/auth/refresh` (never the AMS `/auth/refresh`), saves BOTH rotated tokens, and on failure signs out of ITS portal
// and returns to ITS login page. Nothing here touches `services/api.ts` or the `ams-auth` storage key.

const BASE_URL = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8001/api/v1";

type RetriableConfig = InternalAxiosRequestConfig & { _sapRetried?: boolean };

export function createSapClient(portal: SapPortal, store: SapSessionStore) {
  const client = axios.create({ baseURL: BASE_URL, headers: { "Content-Type": "application/json" } });
  // Single-flight: refresh tokens rotate, so concurrent 401s must share ONE refresh call.
  let refreshing: Promise<string | null> | null = null;

  async function refreshSession(): Promise<string | null> {
    const refresh_token = store.getState().refresh_token;
    if (!refresh_token) return null;
    try {
      const res = await axios.post(`${BASE_URL}/sap/auth/refresh`, { refresh_token });
      const { access_token, refresh_token: rotated, user, portal: p } = res.data;
      if (p !== portal || !access_token || !rotated) return null;
      store.getState().setAuth(user, access_token, rotated);
      return access_token as string;
    } catch {
      return null;
    }
  }

  function expireSession() {
    store.getState().clearAuth();
    if (typeof window !== "undefined") window.location.assign(SAP_PATHS[portal].login);
  }

  client.interceptors.request.use((cfg) => {
    const token = store.getState().access_token;
    if (token) cfg.headers.Authorization = `Bearer ${token}`;
    return cfg;
  });

  client.interceptors.response.use(
    (res) => res,
    async (err: AxiosError) => {
      if (isPasswordChangeRequired(err)) {
        store.getState().markPasswordChangeRequired();
        return Promise.reject(err);
      }
      const cfg = err.config as RetriableConfig | undefined;
      if (err.response?.status === 401 && cfg && !cfg._sapRetried && !isSapAuthEntry(cfg.url) && typeof window !== "undefined") {
        cfg._sapRetried = true;
        refreshing ??= refreshSession().finally(() => { refreshing = null; });
        const token = await refreshing;
        if (token) {
          cfg.headers.Authorization = `Bearer ${token}`;
          return client.request(cfg);
        }
        expireSession();
      }
      return Promise.reject(err);
    }
  );
  return client;
}

/** The single SAP login. A bare request: no portal session exists yet and none of the portal clients (tokens, refresh) is involved. The backend derives the portal from the
 *  account and returns it as `portal`. */
export type SapLoginResult =
  | { otp_required: true; challenge_id: string; email_hint: string }
  | { otp_required?: undefined; access_token: string; refresh_token: string; portal: SapPortal; user: SapUser };

export async function sapLogin(email: string, password: string) {
  return (await axios.post(`${BASE_URL}/sap/auth/login`, { email, password })).data as SapLoginResult;
}

/** Second SAP login step: the emailed OTP for the challenge `sapLogin` returned. */
export async function sapLoginVerify(challenge_id: string, otp: string) {
  return (await axios.post(`${BASE_URL}/sap/auth/login/verify`, { challenge_id, otp })).data as Exclude<SapLoginResult, { otp_required: true }>;
}

export const sapAdminApi = createSapClient("admin", useSapAdminStore);
export const sapStudentApi = createSapClient("student", useSapStudentStore);
export const sapFinanceApi = createSapClient("finance", useSapFinanceStore);
