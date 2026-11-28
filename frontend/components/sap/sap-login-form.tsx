"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
import Image from "next/image";
import { Loader2 } from "lucide-react";
import { toast } from "sonner";
import { SAP_PATHS, sapErrorText, type SapPortal } from "@/lib/sap/session-logic";
import { SAP_PORTALS } from "@/lib/sap/portals";

// SAP Phase 1 — login for ONE SAP portal. Posts to that portal's own endpoint (`/sap/auth/{portal}/login`) with that
// portal's own client and stores the result only in that portal's own store. The backend decides eligibility; this form
// additionally refuses a response that names the other portal.
export function SapLoginForm({ portal }: { portal: SapPortal }) {
  const router = useRouter();
  const { api, store, title } = SAP_PORTALS[portal];
  const setAuth = store((s) => s.setAuth);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [loading, setLoading] = useState(false);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    try {
      const res = await api.post(`/sap/auth/${portal}/login`, { email, password });
      const { access_token, refresh_token, user, portal: p } = res.data;
      if (p !== portal) throw new Error("wrong portal");
      setAuth(user, access_token, refresh_token);
      router.replace(user.must_change_password ? SAP_PATHS[portal].changePassword : SAP_PATHS[portal].home);
    } catch (err: unknown) {
      toast.error(sapErrorText(err, "Login failed."));
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-[#0D6E6E] to-[#1a8a8a] p-4">
      <div className="bg-white rounded-3xl shadow-2xl w-full max-w-md p-8 text-gray-900">
        <div className="flex flex-col items-center mb-8">
          <Image src="/avfu-logo.png" alt="Assam Veterinary And Fishery University logo" width={96} height={96} priority className="mb-4" />
          <h1 className="text-2xl font-bold">AVFU SAP</h1>
          <p className="text-gray-700 text-base mt-1">Semester Admission &amp; Payment</p>
          <p className="text-gray-700 text-base mt-1">{title} sign in</p>
        </div>
        <form onSubmit={handleSubmit} className="space-y-4">
          <div>
            <label className="block text-base font-semibold text-gray-700 mb-1.5" htmlFor="sap-email">Email</label>
            <input id="sap-email" type="email" value={email} onChange={(e) => setEmail(e.target.value)} required autoComplete="username"
              className="w-full border border-gray-300 rounded-xl px-4 py-3 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
          </div>
          <div>
            <label className="block text-base font-semibold text-gray-700 mb-1.5" htmlFor="sap-password">Password</label>
            <input id="sap-password" type="password" value={password} onChange={(e) => setPassword(e.target.value)} required autoComplete="current-password"
              className="w-full border border-gray-300 rounded-xl px-4 py-3 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
          </div>
          <button type="submit" disabled={loading}
            className="w-full py-3 bg-[#0D6E6E] text-white rounded-xl font-bold text-base hover:bg-[#0A5858] transition-colors disabled:opacity-60 flex items-center justify-center gap-2">
            {loading ? <><Loader2 size={18} className="animate-spin" /> Signing in…</> : "Sign In"}
          </button>
        </form>
      </div>
    </div>
  );
}
