"use client";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { SAP_PATHS, type SapPortal } from "@/lib/sap/session-logic";
import { SAP_PORTALS } from "@/lib/sap/portals";

// SAP Phase 1 — minimal landing page that proves the portal is wired to the backend authorization boundary. It calls the
// portal's own overview route (`/sap/{portal}/overview`), which only that portal's session can reach. No SAP business
// functionality exists yet (later phases).
export function SapLanding({ portal }: { portal: SapPortal }) {
  const { api, title } = SAP_PORTALS[portal];
  const { data, isError, isLoading } = useQuery({
    queryKey: ["sap", portal, "overview"],
    queryFn: async () => (await api.get(`/sap/${portal}/overview`)).data as { full_name: string },
  });
  return (
    <div className="max-w-2xl mx-auto bg-white rounded-2xl shadow p-6">
      <h1 className="text-2xl font-bold mb-2">{title} portal</h1>
      {isLoading && <p className="text-gray-600">Checking your session…</p>}
      {isError && <p className="text-red-700">Your session could not be verified.</p>}
      {data && <p className="text-gray-700">Signed in as {data.full_name}. SAP features will appear here as they are released.</p>}
      <Link href={SAP_PATHS[portal].changePassword} className="inline-block mt-4 text-sm text-[#1F3A5F] underline">Change password</Link>
    </div>
  );
}
