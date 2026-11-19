"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
import { Loader2 } from "lucide-react";
import { toast } from "sonner";
import { SAP_PATHS, sapErrorText, type SapPortal } from "@/lib/sap/session-logic";
import { SAP_PORTALS } from "@/lib/sap/portals";

// SAP Phase 1 — the mandatory change-password step for a temporary password (also usable voluntarily). Requires the
// current password; the backend revokes the account's other sessions and keeps this one.
export function SapChangePasswordForm({ portal }: { portal: SapPortal }) {
  const router = useRouter();
  const { api, store } = SAP_PORTALS[portal];
  const user = store((s) => s.user);
  const setUser = store((s) => s.setUser);
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [loading, setLoading] = useState(false);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (next !== confirm) {
      toast.error("New password and confirm password do not match.");
      return;
    }
    setLoading(true);
    try {
      await api.post("/sap/auth/change-password", { current_password: current, new_password: next, confirm_password: confirm });
      if (user) setUser({ ...user, must_change_password: false });
      toast.success("Password changed.");
      router.replace(SAP_PATHS[portal].home);
    } catch (err: unknown) {
      toast.error(sapErrorText(err, "Could not change the password."));
    } finally {
      setLoading(false);
    }
  }

  const field = "w-full border border-gray-300 rounded-xl px-4 py-3 text-base focus:outline-none focus:ring-2 focus:ring-[#1F3A5F]";
  return (
    <div className="max-w-md mx-auto bg-white rounded-2xl shadow p-6 mt-8 text-gray-900">
      <h2 className="text-xl font-bold mb-1">Change password</h2>
      {user?.must_change_password && (
        <p className="text-sm text-amber-700 mb-4">You are using a temporary password. Choose a new password to continue.</p>
      )}
      <form onSubmit={handleSubmit} className="space-y-4 mt-3">
        <input type="password" value={current} onChange={(e) => setCurrent(e.target.value)} required placeholder="Current password" autoComplete="current-password" className={field} />
        <input type="password" value={next} onChange={(e) => setNext(e.target.value)} required minLength={8} placeholder="New password (min. 8 characters)" autoComplete="new-password" className={field} />
        <input type="password" value={confirm} onChange={(e) => setConfirm(e.target.value)} required minLength={8} placeholder="Confirm new password" autoComplete="new-password" className={field} />
        <button type="submit" disabled={loading}
          className="w-full py-3 bg-[#1F3A5F] text-white rounded-xl font-bold text-base disabled:opacity-60 flex items-center justify-center gap-2">
          {loading ? <><Loader2 size={18} className="animate-spin" /> Saving…</> : "Change password"}
        </button>
      </form>
    </div>
  );
}
