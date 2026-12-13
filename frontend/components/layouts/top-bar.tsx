"use client";
// Top-right account bar for every AMS role: user name, Switch Role (only for accounts with more than one role
// assignment), Change Password and Logout. Moved out of the sidebar; behaviour is unchanged.
import { useState } from "react";
import { useRouter } from "next/navigation";
import { useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { KeyRound, LogOut, Repeat, UserCircle2 } from "lucide-react";
import { api } from "@/services/api";
import { ROLES } from "@/lib/utils";
import { DASHBOARD_ROUTE } from "@/lib/navigation";
import { useActiveRoleAssignmentId, useAssignedRoleAssignments, useAuthStore, useRole, useSetUser, useUser } from "@/stores/auth.store";
import { ChangePasswordModal } from "@/components/ui/change-password-modal";

// "HOD — Agriculture (College of …)"; department-less (global) assignments show just the role name.
export function assignmentLabel(a: { role: string; department_name: string | null; college_name?: string | null }): string {
  const roleLabel = ROLES[a.role as keyof typeof ROLES] ?? a.role;
  if (!a.department_name) return a.college_name ? `${roleLabel} — ${a.college_name}` : roleLabel;     // a Dean role carries its own college
  return `${roleLabel} — ${a.department_name}${a.college_name ? ` (${a.college_name})` : ""}`;
}

export function AMSTopBar() {
  const user = useUser();
  const role = useRole();
  const assignments = useAssignedRoleAssignments();
  const activeAssignmentId = useActiveRoleAssignmentId();
  const setUser = useSetUser();
  const clearAuth = useAuthStore((s) => s.clearAuth);
  const router = useRouter();
  const qc = useQueryClient();
  const [switching, setSwitching] = useState(false);
  const [showChangePw, setShowChangePw] = useState(false);

  async function switchRole(assignmentId: string) {
    if (assignmentId === activeAssignmentId || switching) return;
    const target = assignments.find((a) => a.id === assignmentId);
    setSwitching(true);
    try {
      // The backend is the sole source of truth for the new session state; this UI never grants access itself.
      const res = await api.post("/auth/switch-role", { assignment_id: assignmentId });
      setUser(res.data);
      qc.clear();                  // role-scoped lists must be re-fetched under the new role
      router.push(DASHBOARD_ROUTE); // the current page may not exist for the new role
      toast.success(`Switched to ${target ? assignmentLabel(target) : "a different"} mode.`);
    } catch (e: unknown) {
      toast.error((e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "Could not switch role.");
    } finally {
      setSwitching(false);
    }
  }

  function logout() {
    clearAuth();
    qc.clear();   // never show another session's cached data after the next login
    router.push("/login");
  }

  return (
    <header className="sticky top-0 z-20 h-16 bg-white border-b border-gray-200 flex items-center justify-end gap-3 px-4 sm:px-6">
      {assignments.length > 1 && (
        <label className="flex items-center gap-2 text-sm text-gray-600 min-w-0">
          <Repeat size={15} className="shrink-0" />
          <span className="hidden md:inline whitespace-nowrap">Active Role</span>
          <select value={activeAssignmentId ?? ""} disabled={switching} onChange={(e) => switchRole(e.target.value)} aria-label="Switch role"
            className="max-w-[16rem] sm:max-w-xs border border-gray-200 rounded-lg px-2 py-1.5 text-sm text-gray-800 focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:opacity-60">
            {assignments.map((a) => <option key={a.id} value={a.id}>{assignmentLabel(a)}</option>)}
          </select>
        </label>
      )}
      <div className="hidden sm:flex items-center gap-2 min-w-0 pl-3 border-l border-gray-200">
        <UserCircle2 size={22} className="text-[#0D6E6E] shrink-0" />
        <div className="min-w-0 leading-tight">
          <p className="text-sm font-semibold text-gray-900 truncate">{user?.full_name}</p>
          <p className="text-xs text-gray-600 truncate">{ROLES[role as keyof typeof ROLES] ?? role}</p>
        </div>
      </div>
      <button onClick={() => setShowChangePw(true)} title="Change Password" aria-label="Change Password"
        className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-sm text-gray-700 hover:bg-gray-50 hover:text-[#0D6E6E]">
        <KeyRound size={16} /><span className="hidden lg:inline">Change Password</span>
      </button>
      <button onClick={logout} title="Logout" aria-label="Logout"
        className="flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-sm text-gray-700 hover:bg-red-50 hover:text-red-600">
        <LogOut size={16} /><span className="hidden lg:inline">Logout</span>
      </button>
      {showChangePw && <ChangePasswordModal mode="self" onClose={() => setShowChangePw(false)} />}
    </header>
  );
}
