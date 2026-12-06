"use client";
import { useEffect, useState, useSyncExternalStore } from "react";
import { usePathname, useRouter } from "next/navigation";
import Image from "next/image";
import Link from "next/link";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Repeat2, CreditCard, GraduationCap, Inbox, KeyRound, Layers, LayoutDashboard, LogOut, Network, PanelLeftClose, PanelLeftOpen, Receipt, ScrollText, ShieldCheck, Undo2, UserCircle2, Users, CalendarClock, type LucideIcon } from "lucide-react";
import { guardDecision, SAP_NAV, SAP_PATHS, type SapPortal } from "@/lib/sap/session-logic";
import { SAP_PORTALS } from "@/lib/sap/portals";

// SAP authenticated shell of ONE SAP portal. It has the same layout as the AMS app (a fixed, collapsible left sidebar with the AVFU logo and an account bar at
// the top right) but shares NO code with it: its own client-side guard (UX only — the backend authorizes every request), its own navigation and its OWN
// react-query cache, created per portal and cleared on sign-out, so no query data can cross between the AMS app, the SAP Administrator portal, the SAP Finance
// portal and the SAP Student portal. (The AMS sidebar component is never rendered here.)
const SIDEBAR_EXPANDED_PX = 280;
const SIDEBAR_COLLAPSED_PX = 64;
const PREF_KEY = "sap-sidebar-collapsed";
const SMALL_SCREEN = "(max-width: 1023px)";
const subscribeSmall = (cb: () => void) => { const m = window.matchMedia(SMALL_SCREEN); m.addEventListener("change", cb); return () => m.removeEventListener("change", cb); };
const isSmallNow = () => window.matchMedia(SMALL_SCREEN).matches;

export const SAP_NAV_ICON: Record<string, LucideIcon> = {
  Home: LayoutDashboard, Structures: Network, Batches: Layers, Students: Users, Windows: CalendarClock, Clearance: ShieldCheck, Fees: Receipt,
  Payments: CreditCard, "My payments": CreditCard, Admissions: GraduationCap, Admission: GraduationCap, "Finance requests": Inbox, Requests: Inbox, Refunds: Undo2, "Repeat students": Repeat2, Audit: ScrollText,
};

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
  // Expanded / collapsed is remembered per browser; below 1024px the sidebar starts collapsed and, when expanded, opens OVER the page.
  const [collapsedPref, setCollapsedPref] = useState(() => { try { return typeof window !== "undefined" && localStorage.getItem(PREF_KEY) === "1"; } catch { return false; } });
  const isSmall = useSyncExternalStore(subscribeSmall, isSmallNow, () => false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const collapsed = isSmall ? !mobileOpen : collapsedPref;
  function toggleSidebar() {
    if (isSmall) { setMobileOpen((o) => !o); return; }
    setCollapsedPref((c) => { try { localStorage.setItem(PREF_KEY, c ? "0" : "1"); } catch { /* the preference is a convenience only */ } return !c; });
  }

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
  const items = SAP_NAV[portal];
  const changePw = SAP_PATHS[portal].changePassword;
  return (
    <QueryClientProvider client={qc}>
      <div className="min-h-screen bg-[#F5F7FA] text-gray-900">
        <aside style={{ width: collapsed ? SIDEBAR_COLLAPSED_PX : SIDEBAR_EXPANDED_PX }}
          className="fixed left-0 top-0 h-full bg-white border-r border-gray-200 z-40 flex flex-col overflow-hidden transition-all duration-200">
          <div className={`flex items-center h-16 border-b border-gray-200 shrink-0 ${collapsed ? "justify-center px-2" : "gap-3 px-4"}`}>
            {!collapsed && (
              <>
                <Image src="/avfu-logo.png" alt="AVFU logo" width={40} height={40} className="shrink-0" />
                <div className="flex-1 min-w-0">
                  <p className="text-base font-bold text-[#1A1A2E]">AVFU SAP</p>
                  <p className="text-sm text-gray-700 truncate">Admission &amp; Payment</p>
                </div>
              </>
            )}
            <button onClick={toggleSidebar} aria-label={collapsed ? "Expand sidebar" : "Collapse sidebar"} title={collapsed ? "Expand sidebar" : "Collapse sidebar"} aria-expanded={!collapsed}
              className="p-2 rounded-lg text-gray-600 hover:bg-gray-100 hover:text-[#0D6E6E] shrink-0">
              {collapsed ? <PanelLeftOpen size={20} /> : <PanelLeftClose size={20} />}
            </button>
          </div>
          <nav className="flex-1 overflow-y-auto overflow-x-hidden py-3 px-2" aria-label="SAP navigation">
            {items.map((n) => {
              const active = n.href === SAP_PATHS[portal].home ? pathname === n.href : pathname === n.href || pathname.startsWith(n.href + "/");
              const Icon = SAP_NAV_ICON[n.label] ?? LayoutDashboard;
              return (
                <Link key={n.href} href={n.href} onClick={isSmall ? () => setMobileOpen(false) : undefined} title={collapsed ? n.label : undefined} aria-current={active ? "page" : undefined}
                  className={`group flex items-center gap-3 py-2.5 rounded-xl mb-0.5 transition-all relative ${collapsed ? "justify-center px-0" : "px-3"} ${active ? "bg-[#E6F4F4] text-[#0D6E6E] font-semibold" : "text-gray-700 hover:bg-gray-50 hover:text-[#0D6E6E]"}`}>
                  {active && <div className="absolute left-0 top-1.5 bottom-1.5 w-1 rounded-full bg-[#0D6E6E]" />}
                  <Icon size={18} className={`shrink-0 ${active ? "text-[#0D6E6E]" : "text-gray-600 group-hover:text-[#0D6E6E]"}`} />
                  {!collapsed && <span className="text-base leading-snug break-words min-w-0">{n.label}</span>}
                </Link>
              );
            })}
          </nav>
        </aside>
        {isSmall && mobileOpen && <div className="fixed inset-0 bg-black/30 z-30" onClick={() => setMobileOpen(false)} aria-hidden="true" />}
        <div className="transition-all duration-200 min-h-screen" style={{ marginLeft: isSmall || collapsed ? SIDEBAR_COLLAPSED_PX : SIDEBAR_EXPANDED_PX }}>
          <header className="sticky top-0 z-20 h-16 bg-white border-b border-gray-200 flex items-center justify-end gap-3 px-4 sm:px-6">
            <div className="hidden sm:flex items-center gap-2 min-w-0 pl-3">
              <UserCircle2 size={22} className="text-[#0D6E6E] shrink-0" />
              <div className="min-w-0 leading-tight">
                <p className="text-sm font-semibold text-gray-900 truncate">{user?.full_name}</p>
                <p className="text-xs text-gray-600 truncate">{title}</p>
              </div>
            </div>
            <Link href={changePw} title="Change Password" aria-label="Change Password" className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-sm text-gray-700 hover:bg-gray-50 hover:text-[#0D6E6E] border-l border-gray-200 pl-3">
              <KeyRound size={16} /><span className="hidden lg:inline">Change Password</span>
            </Link>
            <button onClick={signOut} title="Sign out" aria-label="Sign out" className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-sm text-gray-700 hover:bg-red-50 hover:text-red-600">
              <LogOut size={16} /><span className="hidden lg:inline">Sign out</span>
            </button>
          </header>
          <main className="p-6">{children}</main>
        </div>
      </div>
    </QueryClientProvider>
  );
}
