"use client";
import { useEffect, useState, useSyncExternalStore } from "react";
import { usePathname, useRouter } from "next/navigation";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { LogOut } from "lucide-react";
import Link from "next/link";
import { guardDecision, SAP_NAV, SAP_PATHS, type SapPortal } from "@/lib/sap/session-logic";
import { SAP_PORTALS } from "@/lib/sap/portals";

// SAP Phase 1 — authenticated shell of ONE SAP portal: its own client-side guard (UX only — the backend authorizes every
// request), its own header (the AMS sidebar is never rendered) and its OWN react-query cache, created per portal and cleared
// on sign-out, so no query data can cross between the AMS app, the SAP Administrator portal and the SAP Student portal.
export function SapPortalShell({ portal, children }: { portal: SapPortal; children: React.ReactNode }) {
  const router = useRouter();
  const pathname = usePathname();
  const { api, store, title } = SAP_PORTALS[portal];
  const user = store((s) => s.user);
  const accessToken = store((s) => s.access_token);
  const clearAuth = store((s) => s.clearAuth);
  // false during server render / hydration, true afterwards (persisted stores only exist in the browser).
  const mounted = useSyncExternalStore(() => () => {}, () => true, () => false);
  const [qc] = useState(() => new QueryClient({ defaultOptions: { queries: { staleTime: 60 * 1000, retry: false } } }));

  const decision = guardDecision({ portal, mounted, user, accessToken, pathname });
  const redirectTo = decision.action === "redirect" ? decision.to : null;
  const redirectClears = decision.action === "redirect" && decision.clear;
  useEffect(() => {
    if (!redirectTo) return;
    if (redirectClears) { clearAuth(); qc.clear(); }
    router.replace(redirectTo);
  }, [redirectTo, redirectClears, clearAuth, qc, router]);

  async function signOut() {
    try { await api.post("/sap/auth/logout"); } catch { /* the session is dropped locally regardless */ }
    clearAuth();
    qc.clear();
    router.replace(SAP_PATHS[portal].login);
  }

  if (decision.action !== "allow") return null;
  return (
    <QueryClientProvider client={qc}>
      <div className="min-h-screen bg-[#F5F7FA] text-gray-900">
        <header className="bg-[#1F3A5F] text-white px-6 py-3 flex items-center justify-between">
          <div>
            <p className="font-bold">Semester Admission &amp; Payment — {title}</p>
            <p className="text-sm text-blue-100">{user?.full_name}</p>
          </div>
          <button onClick={signOut} className="flex items-center gap-2 text-sm bg-white/10 hover:bg-white/20 rounded-lg px-3 py-2">
            <LogOut size={16} /> Sign out
          </button>
        </header>
        <nav className="bg-white border-b border-gray-200 px-6 flex gap-1 overflow-x-auto" aria-label="SAP navigation">
          {SAP_NAV[portal].map((n) => {
            const active = n.href === SAP_PATHS[portal].home ? pathname === n.href : pathname.startsWith(n.href);
            return (
              <Link key={n.href} href={n.href} className={`px-3 py-3 text-sm whitespace-nowrap border-b-2 ${active ? "border-[#1F3A5F] text-[#1F3A5F] font-semibold" : "border-transparent text-gray-600 hover:text-gray-900"}`}>
                {n.label}
              </Link>
            );
          })}
        </nav>
        <main className="p-6">{children}</main>
      </div>
    </QueryClientProvider>
  );
}
