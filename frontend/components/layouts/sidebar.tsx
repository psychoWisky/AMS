"use client";
import { usePathname, useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { useRole, useAssignedRoleAssignments, useActiveRoleAssignmentId, useSetUser } from "@/stores/auth.store";
import { cn, ROLES } from "@/lib/utils";
import { ChevronLeft, ChevronRight, GraduationCap, LogOut, KeyRound, Repeat } from "lucide-react";
import { NAV, DASHBOARD_ROUTE } from "@/lib/navigation";
import { useAuthStore } from "@/stores/auth.store";
import { api } from "@/services/api";
import { useState } from "react";
import { toast } from "sonner";
import { ChangePasswordModal } from "@/components/ui/change-password-modal";

export function AMSSidebar({ collapsed, onToggle }: { collapsed: boolean; onToggle: () => void }) {
  const pathname = usePathname();
  const role = useRole();
  // Multi-role/multi-department task (this revision) — full (role,
  // department) assignments, not just role names, since the same role can
  // now repeat across departments (e.g. HOD — Agriculture AND HOD —
  // Veterinary) and each must be independently selectable.
  const assignments = useAssignedRoleAssignments();
  const activeAssignmentId = useActiveRoleAssignmentId();
  const setUser = useSetUser();
  const clearAuth = useAuthStore((s) => s.clearAuth);
  const router = useRouter();
  const qc = useQueryClient();
  // Issue 6: self-service password change available to EVERY role, not just
  // students — surfaced here (near Logout) since it applies regardless of
  // which nav items a given role sees.
  const [showChangePw, setShowChangePw] = useState(false);
  // Multi-role/role-switching task — only shown when the account actually
  // has more than one assigned role (Section 24). Switching calls the
  // backend-authoritative POST /auth/switch-role and treats its response as
  // the sole source of truth for the new session state — this UI never
  // grants access on its own (Section 40).
  const [switching, setSwitching] = useState(false);

  // `hidden: true` (Admission/Admit Card hiding task) removes an entry from the
  // sidebar only — canAccessRoute() still consults the full NAV list, so direct
  // URL access keeps exactly the same role gate it had before this flag existed.
  const visible = NAV.filter((n) => !n.hidden && (n.roles.length === 0 || !role || n.roles.includes(role)));

  // Multi-role/multi-department task — the label a user actually needs to
  // tell "HOD — Agriculture" apart from "HOD — Veterinary"; department-less
  // (global) assignments show just the role name.
  function assignmentLabel(a: { role: string; department_name: string | null; college_name?: string | null }): string {
    const roleLabel = ROLES[a.role as keyof typeof ROLES] ?? a.role;
    if (!a.department_name) return roleLabel;
    return `${roleLabel} — ${a.department_name}${a.college_name ? ` (${a.college_name})` : ""}`;
  }

  async function switchRole(assignmentId: string) {
    if (assignmentId === activeAssignmentId || switching) return;
    const target = assignments.find((a) => a.id === assignmentId);
    setSwitching(true);
    try {
      const res = await api.post("/auth/switch-role", { assignment_id: assignmentId });
      setUser(res.data);
      // Role-dependent lists (offerings, registrations, gradesheets, etc.)
      // are scoped server-side by active role — clear the cache so every
      // page re-fetches under the new role instead of showing stale data
      // fetched under the old one (mirrors logout's existing qc.clear()).
      qc.clear();
      // Every successful switch lands on the Dashboard (product requirement):
      // the page being viewed may not be available to the new active
      // assignment. Only reached after the backend accepted the switch.
      router.push(DASHBOARD_ROUTE);
      toast.success(`Switched to ${target ? assignmentLabel(target) : "a different"} mode.`);
    } catch (e: unknown) {
      toast.error((e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "Could not switch role.");
    } finally {
      setSwitching(false);
    }
  }

  async function logout() {
    clearAuth();
    // Cross-account stale-cache fix: logout previously only cleared the auth
    // store — the single app-wide QueryClient (created once in providers.tsx,
    // 5-minute staleTime) survives this client-side navigation, so a
    // freshly-logged-in user (even a different account, in the same browser
    // tab) could see another session's still-"fresh" cached query results
    // for up to 5 minutes (e.g. a Course Request list fetched empty just
    // before a student registered). Clearing the cache on every logout
    // guarantees the next login always starts from a clean slate.
    qc.clear();
    router.push("/login");
  }

  return (
    <aside style={{ width: collapsed ? 64 : 220 }}
      className="fixed left-0 top-0 h-full bg-white border-r border-gray-200 z-30 flex flex-col overflow-hidden transition-all duration-200">
      {/* Brand */}
      <div className="flex items-center gap-3 px-4 h-16 border-b border-gray-200 shrink-0">
        <div className="w-9 h-9 rounded-xl bg-[#0D6E6E] flex items-center justify-center shrink-0">
          <GraduationCap size={18} className="text-white" />
        </div>
        {!collapsed && (
          <div>
            <p className="text-base font-bold text-[#1A1A2E]">AVFU AMS</p>
            <p className="text-sm text-gray-700">Academic System</p>
          </div>
        )}
      </div>

      {/* Nav */}
      <nav className="flex-1 overflow-y-auto py-3 px-2">
        {visible.map((item) => {
          const active = pathname.startsWith(item.href);
          return (
            <a key={item.href} href={item.href} title={collapsed ? item.label : undefined}
              className={cn("group flex items-center gap-3 px-3 py-2.5 rounded-xl mb-0.5 transition-all relative",
                active ? "bg-[#E6F4F4] text-[#0D6E6E] font-semibold" : "text-gray-700 hover:bg-gray-50 hover:text-[#0D6E6E]")}>
              {active && <div className="absolute left-0 top-1.5 bottom-1.5 w-1 rounded-full bg-[#0D6E6E]" />}
              <item.icon size={18} className={cn("shrink-0", active ? "text-[#0D6E6E]" : "text-gray-600 group-hover:text-[#0D6E6E]")} />
              {!collapsed && <span className="text-base truncate">{item.label}</span>}
            </a>
          );
        })}
      </nav>

      {/* Bottom */}
      <div className="px-2 pb-3 shrink-0 space-y-1">
        {assignments.length > 1 && !collapsed && (
          <div className="px-1 pb-1">
            <label className="flex items-center gap-1.5 text-sm text-gray-600 mb-1"><Repeat size={13} />Active Role</label>
            <select
              value={activeAssignmentId ?? ""}
              disabled={switching}
              onChange={(e) => switchRole(e.target.value)}
              className="w-full border border-gray-200 rounded-lg px-2 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:opacity-60"
            >
              {assignments.map((a) => (
                <option key={a.id} value={a.id}>{assignmentLabel(a)}</option>
              ))}
            </select>
          </div>
        )}
        <button onClick={() => setShowChangePw(true)} title={collapsed ? "Change Password" : undefined}
          className="w-full flex items-center gap-3 px-3 py-2.5 rounded-xl text-gray-700 hover:bg-gray-50 hover:text-[#0D6E6E] transition-colors">
          <KeyRound size={18} className="shrink-0" />
          {!collapsed && <span className="text-base">Change Password</span>}
        </button>
        <button onClick={logout} title={collapsed ? "Logout" : undefined}
          className="w-full flex items-center gap-3 px-3 py-2.5 rounded-xl text-gray-700 hover:bg-red-50 hover:text-red-600 transition-colors">
          <LogOut size={18} className="shrink-0" />
          {!collapsed && <span className="text-base">Logout</span>}
        </button>
        <button onClick={onToggle}
          className="w-full flex items-center justify-center gap-2 py-2 text-sm text-gray-600 hover:text-[#0D6E6E] transition-colors">
          {collapsed ? <ChevronRight size={15} /> : <><ChevronLeft size={15} /><span className="text-base">Collapse</span></>}
        </button>
      </div>
      {showChangePw && <ChangePasswordModal mode="self" onClose={() => setShowChangePw(false)} />}
    </aside>
  );
}
