// SAP Phase 2 — pure display helpers (no React, axios or path aliases, so scripts/check-sap-phase2-ui.mjs can execute it directly).
// Everything here is presentation only: statuses shown to users always come from the backend, never from the browser.

export type Tone = "gray" | "blue" | "green" | "amber" | "red";

export const PAYMENT_STATUS_LABEL: Record<string, string> = {
  created: "Payment created", initiated: "Online payment started", pending: "Online payment pending",
  gateway_verified: "Verified by gateway — awaiting administrator confirmation", awaiting_evidence: "Awaiting your proof of payment",
  awaiting_offline_review: "Proof submitted — awaiting administrator review", confirmed: "Payment confirmed by administrator",
  rejected: "Payment rejected", failed: "Payment failed", cancelled: "Payment cancelled", expired: "Payment expired", needs_review: "Held for administrator review",
  returned_for_correction: "Proof returned for correction", verified_awaiting_confirmation: "Verified — awaiting administrator confirmation",
};

/** Why a payment is held for administrator review (structured reason from the server; null for rows that predate it). */
export const REVIEW_REASON_LABEL: Record<string, string> = {
  late_success_after_expiry: "Late success after expiry", late_success_after_close: "Late success after the attempt was closed",
  amount_mismatch: "Amount differs from the fee", currency_mismatch: "Currency differs from the fee",
  transaction_reference_mismatch: "Gateway transaction reference differs", transaction_reference_conflict: "Gateway transaction reference belongs to another payment",
  gateway_contradiction: "Gateway contradicts an earlier verification", duplicate_payment: "Duplicate payment (fee already paid)",
  obligation_already_paid: "Fee was paid by another payment", other: "Other", unspecified: "Not recorded",
};

/** Reconciliation finding kinds (reporting only: a finding never changes a payment). */
export const FINDING_KIND_LABEL: Record<string, string> = {
  gateway_unresolved: "Expired without a gateway answer", verification_error: "Gateway could not be queried", unprocessed_callback: "Callback received but not processed",
  late_success: "Late success", amount_or_reference_mismatch: "Amount / currency / reference mismatch", duplicate_payment: "Duplicate payment",
  manual_review: "Awaiting manual review", verified_unconfirmed: "Verified, awaiting confirmation", confirmed_not_admitted: "Paid, awaiting final admission confirmation",
};

export const ATTEMPT_OUTCOME_LABEL: Record<string, string> = {
  ok: "answered", unknown_status: "unrecognised status", timeout: "gateway timed out", connection: "gateway unreachable", service_error: "gateway error",
  rejected: "request refused", malformed_response: "unusable response", not_configured: "gateway not configured", error: "error",
};

/** Whole hours (or days) since an ISO timestamp, for queue ageing. Presentation only. */
export function ageOf(iso: string | null | undefined, now: number = Date.now()): string {
  if (!iso) return "—";
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return "—";
  const h = Math.max(0, Math.floor((now - t) / 3600000));
  return h < 48 ? `${h} h` : `${Math.floor(h / 24)} d`;
}

export const ADMISSION_STATUS_LABEL: Record<string, string> = {
  applied: "Applied — clearance pending", clearance_approved: "Clearance approved — fee payable", awaiting_confirmation: "Paid — awaiting admission confirmation",
  completed: "Admission confirmed", rejected: "Admission rejected", cancelled: "Admission cancelled", needs_review: "Held for administrator review",
};

export const CLEARANCE_STATUS_LABEL: Record<string, string> = {
  not_submitted: "Not submitted", submitted: "Submitted — awaiting review", resubmitted: "Resubmitted — awaiting review",
  returned_for_correction: "Returned for correction", approved: "Approved",
};

const TONES: Record<string, Tone> = {
  completed: "green", approved: "green", confirmed: "green", paid: "green", open: "green", active: "green", eligible: "green", accepted: "green",
  applied: "blue", submitted: "blue", resubmitted: "blue", initiated: "blue", pending: "blue", created: "gray", draft: "gray", retired: "gray", closed: "gray", issued: "blue",
  clearance_approved: "green", awaiting_confirmation: "amber", awaiting_evidence: "amber", awaiting_offline_review: "amber", gateway_verified: "amber",
  verified_awaiting_confirmation: "amber", returned_for_correction: "amber", returned: "amber", reopened: "amber", not_submitted: "gray", needs_review: "amber",
  failed: "red", rejected: "red", cancelled: "red", expired: "red", ineligible: "red",
  unavailable: "red", degraded: "amber", stale: "red", running: "green", never_run: "amber", mismatch: "red", not_success: "red",
};

export function toneOf(status: string | null | undefined): Tone {
  return (status && TONES[status]) || "gray";
}

export function label(map: Record<string, string>, key: string | null | undefined): string {
  if (!key) return "—";
  return map[key] ?? key.replace(/_/g, " ");
}

/** Money arrives from the API as a two-decimal string; never computed in the browser. */
export function fmtMoney(v: string | number | null | undefined, currency = "INR"): string {
  if (v === null || v === undefined || v === "") return "—";
  const n = typeof v === "number" ? v : Number(v);
  if (!Number.isFinite(n)) return String(v);
  const sym = currency === "INR" ? "₹" : `${currency} `;
  return `${sym}${n.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" });
}

/** A deep-link id (`?open=<id>`) is used only when it is a well-formed UUID; anything else (including path fragments such as `../audit`) is ignored, so it can never be put into an API path. */
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
export function uuidOrNull(v: string | null | undefined): string | null {
  return typeof v === "string" && UUID_RE.test(v) ? v : null;
}

/** A mandatory remark must contain a non-whitespace character (the backend enforces the same rule). */
export function remarkOk(s: string | null | undefined): boolean {
  return !!s && s.trim().length > 0;
}

/** The payment reference is the ONLY thing read from a gateway-return URL. Anything else in the URL is ignored. */
export function refFromSearch(search: string): string | null {
  const v = new URLSearchParams(search).get("ref");
  return v && /^[A-Za-z0-9-]{1,64}$/.test(v) ? v : null;
}

/** Fresh Idempotency-Key for one payment intent (kept for retries of that same intent). */
export function newIdempotencyKey(): string {
  const c = (globalThis as { crypto?: { randomUUID?: () => string } }).crypto;
  return c?.randomUUID ? c.randomUUID().replace(/-/g, "") : `k${Date.now().toString(36)}${Math.random().toString(36).slice(2, 12)}`;
}

/** Terms-per-year layout for the structure editor: sequence n -> (year, term-in-year). */
export function layoutTerms(count: number, perYear: number): { sequence_no: number; year_no: number; term_in_year: number }[] {
  const per = Math.max(1, Math.floor(perYear));
  return Array.from({ length: Math.max(0, Math.floor(count)) }, (_, i) => ({ sequence_no: i + 1, year_no: Math.floor(i / per) + 1, term_in_year: (i % per) + 1 }));
}
