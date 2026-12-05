"use client";
import { useState } from "react";
import { useRouter } from "next/navigation";
import { api } from "@/services/api";
import { useAuthStore } from "@/stores/auth.store";
import { toast } from "sonner";
import { Eye, EyeOff, Loader2 } from "lucide-react";
import Image from "next/image";

export default function LoginPage() {
  const router = useRouter();
  const setAuth = useAuthStore((s) => s.setAuth);
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [showPw, setShowPw] = useState(false);
  const [challenge, setChallenge] = useState<{ id: string; hint: string } | null>(null);   // set once the password is accepted: step 2 asks for the emailed OTP
  const [otp, setOtp] = useState("");
  const [loading, setLoading] = useState(false);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    try {
      const res = challenge
        ? await api.post("/auth/login/verify", { challenge_id: challenge.id, otp })
        : await api.post("/auth/login", { email, password });
      if (res.data.otp_required) {
        setChallenge({ id: res.data.challenge_id, hint: res.data.email_hint });
        setOtp("");
        toast.success("An OTP has been sent to your email.");
        return;
      }
      const { access_token, refresh_token, user } = res.data;
      setAuth(user, access_token, refresh_token);
      toast.success(`Welcome, ${user.full_name}!`);
      router.push("/dashboard");
    } catch (err: unknown) {
      const msg = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      toast.error(msg ?? "Login failed.");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-gradient-to-br from-[#0D6E6E] to-[#1a8a8a] p-4">
      <div className="bg-white rounded-3xl shadow-2xl w-full max-w-md p-8 text-gray-900">
        <div className="flex flex-col items-center mb-8">
          <Image src="/avfu-logo.png" alt="Assam Veterinary And Fishery University logo" width={96} height={96} priority className="mb-4" />
          <h1 className="text-2xl font-bold text-gray-900">AVFU AMS</h1>
          <p className="text-gray-700 text-base mt-1">Academic Management System</p>
        </div>

        <form onSubmit={handleSubmit} className="space-y-4">
          {challenge ? (
            <div>
              <label className="block text-base font-semibold text-gray-700 mb-1.5">One-time password</label>
              <p className="text-sm text-gray-600 mb-2">Enter the 6-digit code sent to {challenge.hint}.</p>
              <input type="text" inputMode="numeric" autoComplete="one-time-code" autoFocus value={otp} onChange={(e) => setOtp(e.target.value)} required
                placeholder="123456"
                className="w-full border border-gray-300 rounded-xl px-4 py-3 text-base tracking-widest focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
            </div>
          ) : (
            <>
          <div>
            <label className="block text-base font-semibold text-gray-700 mb-1.5">Email</label>
            <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} required
              placeholder="your@avfu.ac.in"
              className="w-full border border-gray-300 rounded-xl px-4 py-3 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
          </div>
          <div>
            <label className="block text-base font-semibold text-gray-700 mb-1.5">Password</label>
            <div className="relative">
              <input type={showPw ? "text" : "password"} value={password} onChange={(e) => setPassword(e.target.value)} required
                placeholder="••••••••"
                className="w-full border border-gray-300 rounded-xl px-4 py-3 pr-12 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
              <button type="button" onClick={() => setShowPw((v) => !v)} aria-label={showPw ? "Hide password" : "Show password"}
                className="absolute inset-y-0 right-0 px-4 text-gray-500 hover:text-gray-800">
                {showPw ? <EyeOff size={20} /> : <Eye size={20} />}
              </button>
            </div>
          </div>
            </>
          )}
          <button type="submit" disabled={loading}
            className="w-full py-3 bg-[#0D6E6E] text-white rounded-xl font-bold text-base hover:bg-[#178F8F] transition-colors disabled:opacity-60 flex items-center justify-center gap-2">
            {loading ? <><Loader2 size={18} className="animate-spin" /> Signing in…</> : challenge ? "Verify & Sign In" : "Sign In"}
          </button>
          {challenge && (
            <button type="button" onClick={() => { setChallenge(null); setOtp(""); }} className="w-full text-sm text-gray-600 hover:text-gray-900">Back to password</button>
          )}
        </form>
      </div>
    </div>
  );
}
