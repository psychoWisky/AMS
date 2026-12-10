import axios from "axios";
import { toast } from "sonner";
import { AMS_STORAGE_KEY, AMS_TOKENS_ROTATED_EVENT, createAmsRefresher, readAmsTokens } from "@/lib/ams-refresh";

export const api = axios.create({
  baseURL: process.env.NEXT_PUBLIC_API_URL || "http://localhost:8001/api/v1",
  headers: { "Content-Type": "application/json" },
});

api.interceptors.request.use((cfg) => {
  if (typeof window !== "undefined") {
    const { access_token } = readAmsTokens(localStorage);
    if (access_token) cfg.headers.Authorization = `Bearer ${access_token}`;
  }
  return cfg;
});

// The backend rotates the refresh token on every refresh, so both tokens are saved (lib/ams-refresh.ts) and concurrent 401s
// share a single refresh call. The refresh itself uses the bare `axios` (no interceptors) so a failing refresh cannot recurse.
const refresher = createAmsRefresher({
  storage: { getItem: (k) => localStorage.getItem(k), setItem: (k, v) => localStorage.setItem(k, v) },
  call: async (refresh_token) => (await axios.post(`${api.defaults.baseURL}/auth/refresh`, { refresh_token })).data,
  onExpired: () => {
    localStorage.removeItem(AMS_STORAGE_KEY);
    window.location.href = "/login";
  },
  onRotated: (tokens) => window.dispatchEvent(new CustomEvent(AMS_TOKENS_ROTATED_EVENT, { detail: tokens })),
});

api.interceptors.response.use(
  (res) => res,
  async (err) => {
    const cfg = err.config as (typeof err.config & { _amsRetried?: boolean }) | undefined;
    if (err.response?.status === 401 && typeof window !== "undefined" && cfg && !cfg._amsRetried) {
      const sent = String(cfg.headers?.Authorization ?? "").replace(/^Bearer\s+/i, "") || null;
      const token = await refresher.recover(sent);
      if (token) {
        cfg._amsRetried = true;
        cfg.headers.Authorization = `Bearer ${token}`;
        return api.request(cfg);
      }
    }
    return Promise.reject(err);
  }
);

// Every AMS document/PDF endpoint (Thesis, Migration, Progress Report, ...) requires the same
// Bearer-token authentication as every other API call — there is no cookie-based auth anywhere
// in this app. A plain `window.open(apiUrl, "_blank")` opens a brand-new, unauthenticated
// browser navigation that never passes through this file's request interceptor, so the backend
// correctly (and necessarily) rejects it with 401 "Not authenticated". This helper is the fix:
// fetch the file through the authenticated `api` client as a Blob, then open THAT object URL
// (which carries no auth requirement of its own — the browser already has the bytes) in a new
// tab, preserving the existing "opens in a new tab to view/print" UX exactly. Reuse this for
// every View/Print action instead of building a raw URL — never re-introduce the broken pattern.
export async function viewFileInNewTab(path: string, params?: Record<string, string>): Promise<void> {
  const loading = toast.loading("Opening document…");
  let res;
  try { res = await api.get(path, { params, responseType: "blob" }); } finally { toast.dismiss(loading); }
  const url = window.URL.createObjectURL(res.data);
  window.open(url, "_blank");
  // Revoked well after the new tab has had time to load the blob — revoking immediately can
  // race the new tab's own fetch of the object URL in some browsers.
  setTimeout(() => window.URL.revokeObjectURL(url), 60_000);
}

// `responseType: "blob"` means an error response body (e.g. the JSON {"detail": "..."} from a
// 403/404) arrives as a Blob too, not parsed JSON — this decodes it back to the same shape
// `apiErrorMessage` already expects, so every blob-fetching action gets the real backend message
// instead of a generic fallback.
export async function blobErrorMessage(e: unknown, fallback: string): Promise<string> {
  const data = (e as { response?: { data?: unknown } })?.response?.data;
  if (data instanceof Blob) {
    try {
      const parsed = JSON.parse(await data.text());
      if (typeof parsed?.detail === "string") return parsed.detail;
    } catch { /* not JSON — keep the fallback */ }
  }
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail[0]?.msg) return String(detail[0].msg);
  return fallback;
}
