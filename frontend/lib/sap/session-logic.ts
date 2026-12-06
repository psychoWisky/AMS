// SAP Phase 1/4 — pure, framework-free decision logic for the three SAP portals (Administrator / Student / Finance & Accounts). Kept free of React,
// axios and path aliases so scripts/check-sap-isolation.mjs can execute it directly. Everything here is UX only: the
// backend (`get_sap_user` and the `/sap/**` dependencies) is the actual security boundary and re-validates every request.

export type SapPortal = "admin" | "student" | "finance";

export interface SapUser {
  id: string;
  email: string;
  full_name: string;
  portal: SapPortal;
  must_change_password: boolean;
  student_roll?: string | null;
}

// ONE login page for all three portals (the server finds the portal from the account); each portal keeps its own home and change-password page.
export const SAP_PATHS: Record<SapPortal, { login: string; home: string; changePassword: string }> = {
  admin: { login: "/sap/login", home: "/sap/admin", changePassword: "/sap/admin/change-password" },
  student: { login: "/sap/login", home: "/sap", changePassword: "/sap/change-password" },
  finance: { login: "/sap/login", home: "/sap/finance", changePassword: "/sap/finance/change-password" },
};

export const SAP_STORAGE_KEYS: Record<SapPortal, string> = { admin: "sap-admin-auth", student: "sap-student-auth", finance: "sap-finance-auth" };

export type GuardDecision =
  | { action: "wait" }
  | { action: "allow" }
  | { action: "redirect"; to: string; clear: boolean };

/** What a portal's authenticated layout should do for the current session state. */
export function guardDecision(args: {
  portal: SapPortal;
  mounted: boolean;
  user: SapUser | null;
  accessToken: string | null;
  pathname: string;
}): GuardDecision {
  const { portal, mounted, user, accessToken, pathname } = args;
  const paths = SAP_PATHS[portal];
  if (!mounted) return { action: "wait" };
  if (!user || !accessToken) return { action: "redirect", to: paths.login, clear: false };
  // A session of the other portal (or a tampered/legacy value) never renders this portal's pages.
  if (user.portal !== portal) return { action: "redirect", to: paths.login, clear: true };
  // Temporary password: nothing but the change-password page until it is changed (the backend enforces this too).
  if (user.must_change_password && pathname !== paths.changePassword) {
    return { action: "redirect", to: paths.changePassword, clear: false };
  }
  return { action: "allow" };
}

/** True for the backend's 403 `password_change_required` (a gated route called while the password is still temporary). */
export function isPasswordChangeRequired(err: unknown): boolean {
  const r = (err as { response?: { status?: number; data?: { detail?: unknown } } })?.response;
  const d = r?.data?.detail as { code?: string } | string | undefined;
  return r?.status === 403 && typeof d === "object" && d !== null && d.code === "password_change_required";
}

/** Login / refresh calls must never trigger the silent-refresh-and-retry path. */
export function isSapAuthEntry(url: string | undefined): boolean {
  return !!url && /\/sap\/auth\/(login|admin\/login|student\/login|finance\/login|refresh)$/.test(url.split("?")[0]);
}

export function sapErrorText(err: unknown, fallback: string): string {
  const d = (err as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof d === "string") return d;
  if (d && typeof d === "object" && "message" in d && typeof (d as { message: unknown }).message === "string") {
    return (d as { message: string }).message;
  }
  if (Array.isArray(d) && d[0]?.msg) return String(d[0].msg);
  return fallback;
}

// SAP Phase 2 — portal navigation (UX only; every route is authorized by the backend).
export const SAP_NAV: Record<SapPortal, { href: string; label: string }[]> = {
  admin: [
    { href: "/sap/admin", label: "Home" }, { href: "/sap/admin/structures", label: "Structures" }, { href: "/sap/admin/batches", label: "Batches" },
    { href: "/sap/admin/students", label: "Students" }, { href: "/sap/admin/windows", label: "Windows" }, { href: "/sap/admin/clearance", label: "Clearance" },
    { href: "/sap/admin/fees", label: "Fees" }, { href: "/sap/admin/payments", label: "Payments" }, { href: "/sap/admin/admissions", label: "Admissions" },
    { href: "/sap/admin/finance-requests", label: "Finance requests" }, { href: "/sap/admin/refunds", label: "Refunds" },
    { href: "/sap/admin/repeat-students", label: "Repeat students" }, { href: "/sap/admin/audit", label: "Audit" },
  ],
  student: [
    { href: "/sap", label: "Home" }, { href: "/sap/admission", label: "Admission" }, { href: "/sap/payments", label: "My payments" },
  ],
  finance: [
    { href: "/sap/finance", label: "Home" }, { href: "/sap/finance/requests", label: "Requests" }, { href: "/sap/finance/refunds", label: "Refunds" },
    { href: "/sap/finance/payments", label: "Payments" },
  ],
};
