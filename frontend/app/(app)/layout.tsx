"use client";
import { useState, useEffect, useSyncExternalStore } from "react";
import { useRouter, usePathname } from "next/navigation";
import { useIsLoggedIn, useUser } from "@/stores/auth.store";
import { AMSSidebar, SIDEBAR_COLLAPSED_PX, SIDEBAR_EXPANDED_PX } from "@/components/layouts/sidebar";
import { AMSTopBar } from "@/components/layouts/top-bar";
import { AccessDenied } from "@/components/ui/access-denied";
import { ForcePasswordChange } from "@/components/ui/force-password-change";
import { canAccessRoute, STUDENT_PROFILE_GATE_ALLOWLIST } from "@/lib/navigation";

// BUSINESS_LOGIC.md Section N (student profile-completion gating) — routes a
// student with an incomplete mandatory profile may still reach directly (via
// sidebar or URL); everything else redirects to Student Management. This is
// the single, centralized enforcement point for the "sidebar stays visible,
// but clicking a restricted module must not bypass the gate" requirement —
// no per-page/per-route guard hacks. (The allowlist lives in lib/navigation.ts so the Dashboard tiles use it too.)

// Expanded/collapsed is remembered per browser (default: expanded). Below 1024px the sidebar starts collapsed and,
// when expanded, opens OVER the page instead of squeezing it.
const SIDEBAR_PREF_KEY = "ams-sidebar-collapsed";
const SMALL_SCREEN = "(max-width: 1023px)";
const subscribeSmall = (cb: () => void) => { const m = window.matchMedia(SMALL_SCREEN); m.addEventListener("change", cb); return () => m.removeEventListener("change", cb); };
const isSmallNow = () => window.matchMedia(SMALL_SCREEN).matches;

export default function AppLayout({ children }: { children: React.ReactNode }) {
  const isLoggedIn = useIsLoggedIn();
  const user = useUser();
  const router = useRouter();
  const pathname = usePathname();
  const [collapsedPref, setCollapsedPref] = useState(() => typeof window !== "undefined" && localStorage.getItem(SIDEBAR_PREF_KEY) === "1");
  const isSmall = useSyncExternalStore(subscribeSmall, isSmallNow, () => false);
  const [mobileOpen, setMobileOpen] = useState(false);
  const collapsed = isSmall ? !mobileOpen : collapsedPref;
  function toggleSidebar() {
    if (isSmall) { setMobileOpen((o) => !o); return; }
    setCollapsedPref((c) => { localStorage.setItem(SIDEBAR_PREF_KEY, c ? "0" : "1"); return !c; });
  }
  const [mounted, setMounted] = useState(false);

  useEffect(() => { setMounted(true); }, []);

  useEffect(() => {
    if (mounted && !isLoggedIn) router.replace("/login");
  }, [mounted, isLoggedIn, router]);

  // Multi-role/role-switching task — gated on the session's ACTIVE role, not
  // the legacy primary `role` field, so a (currently hypothetical) student
  // who also holds another role is only gated while actually acting as a
  // student; switching away from Student mode lifts the gate, exactly as it
  // would for a single-role student switching back would re-apply it.
  const activeRole = user?.active_role ?? user?.role;

  useEffect(() => {
    if (!mounted || !user) return;
    if (user.must_change_password) return;   // the password comes first; the profile gate applies after it
    if (activeRole !== "student" || user.profile_complete) return;
    if (!STUDENT_PROFILE_GATE_ALLOWLIST.some((p) => pathname.startsWith(p))) {
      router.replace("/student-management");
    }
  }, [mounted, user, activeRole, pathname, router]);

  if (!mounted || !isLoggedIn) return null;
  // BUSINESS_LOGIC.md AU.6 — a temporary password replaces the whole app (no menu, no page) until it is changed.
  if (user?.must_change_password) return <ForcePasswordChange />;
  if (user && activeRole === "student" && !user.profile_complete && !STUDENT_PROFILE_GATE_ALLOWLIST.some((p) => pathname.startsWith(p))) {
    return null;
  }

  // Route guard (UX only — the backend authorizes every request itself).
  // Decided from the session's ACTIVE role, never from the set of roles the
  // account merely holds elsewhere, so an inactive assignment grants nothing.
  // The page component is not mounted at all when denied, so it fires none
  // of its role-restricted requests.
  const routeAllowed = canAccessRoute(pathname, activeRole, user?.program_level);

  return (
    <div className="min-h-screen bg-[#F5F7FA] text-gray-900">
      <AMSSidebar collapsed={collapsed} onToggle={toggleSidebar} onNavigate={isSmall ? () => setMobileOpen(false) : undefined} />
      {isSmall && mobileOpen && <div className="fixed inset-0 bg-black/30 z-30" onClick={() => setMobileOpen(false)} aria-hidden="true" />}
      <div className="transition-all duration-200 min-h-screen"
        style={{ marginLeft: isSmall || collapsed ? SIDEBAR_COLLAPSED_PX : SIDEBAR_EXPANDED_PX }}>
        <AMSTopBar />
        <main>{routeAllowed ? children : <AccessDenied />}</main>
      </div>
    </div>
  );
}
