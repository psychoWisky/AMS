"use client";
// First login with a temporary password (BUSINESS_LOGIC.md AU.6): a full-screen page instead of the whole app — no
// menu, no other page — until the password is changed. Rendered by app/(app)/layout.tsx while must_change_password.
import { useState } from "react";
import Image from "next/image";
import { useRouter } from "next/navigation";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Eye, EyeOff, KeyRound, LogOut } from "lucide-react";
import { api } from "@/services/api";
import { DASHBOARD_ROUTE } from "@/lib/navigation";
import { useAuthStore, useSetUser, useUser } from "@/stores/auth.store";
import { PasswordRules, passwordValid } from "@/components/ui/password-rules";

function Field({ label, value, onChange }: { label: string; value: string; onChange: (v: string) => void }) {
  const [show, setShow] = useState(false);
  return (
    <label className="block">
      <span className="block text-base font-semibold text-gray-700 mb-1">{label}</span>
      <span className="relative block">
        <input type={show ? "text" : "password"} value={value} onChange={(e) => onChange(e.target.value)} autoComplete="new-password"
          className="w-full border border-gray-300 rounded-xl px-3 py-2.5 pr-10 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
        <button type="button" onClick={() => setShow((s) => !s)} aria-label={show ? "Hide password" : "Show password"}
          className="absolute right-3 top-1/2 -translate-y-1/2 text-gray-500 hover:text-gray-700">
          {show ? <EyeOff size={16} /> : <Eye size={16} />}
        </button>
      </span>
    </label>
  );
}

export function ForcePasswordChange() {
  const user = useUser();
  const setUser = useSetUser();
  const clearAuth = useAuthStore((s) => s.clearAuth);
  const qc = useQueryClient();
  const router = useRouter();
  const [pw, setPw] = useState("");
  const [confirm, setConfirm] = useState("");
  const change = useMutation({
    mutationFn: () => api.post("/auth/change-password", { new_password: pw, confirm_password: confirm }),
    onSuccess: () => {
      toast.success("Password changed. Other sessions of your account have been logged out.");
      if (user) setUser({ ...user, must_change_password: false });
      router.replace(DASHBOARD_ROUTE);
    },
    onError: (e: unknown) => {
      const d = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      toast.error(typeof d === "string" ? d : Array.isArray(d) && d[0]?.msg ? String(d[0].msg).replace(/^Value error, /, "") : "Could not change the password.");
    },
  });
  const logout = () => { clearAuth(); qc.clear(); router.push("/login"); };

  return (
    <div className="min-h-screen bg-[#F5F7FA] flex items-center justify-center p-4">
      <form onSubmit={(e) => { e.preventDefault(); if (passwordValid(pw, confirm)) change.mutate(); }}
        className="bg-white rounded-2xl shadow-xl border border-gray-200 w-full max-w-md p-7 space-y-5">
        <div className="flex flex-col items-center text-center gap-2">
          <Image src="/avfu-logo.png" alt="AVFU" width={64} height={64} />
          <h1 className="text-2xl font-bold text-gray-900 flex items-center gap-2"><KeyRound size={22} className="text-[#0D6E6E]" />Set your new password</h1>
          <p className="text-sm text-gray-600">
            {user?.full_name ? `Welcome, ${user.full_name}. ` : ""}You signed in with a temporary password. Choose your own password to continue.
          </p>
        </div>
        <Field label="New Password" value={pw} onChange={setPw} />
        <Field label="Confirm New Password" value={confirm} onChange={setConfirm} />
        <PasswordRules password={pw} confirm={confirm} />
        <button type="submit" disabled={!passwordValid(pw, confirm) || change.isPending}
          className="w-full py-2.5 bg-[#0D6E6E] text-white rounded-xl text-base font-bold hover:bg-[#178F8F] disabled:opacity-50">
          {change.isPending ? "Saving…" : "Set Password and Continue"}
        </button>
        <button type="button" onClick={logout} className="w-full flex items-center justify-center gap-1.5 text-sm text-gray-600 hover:text-gray-900">
          <LogOut size={14} /> Log out
        </button>
      </form>
    </div>
  );
}
