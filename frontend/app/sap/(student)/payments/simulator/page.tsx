"use client";
import { Suspense, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { useMutation } from "@tanstack/react-query";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { refFromSearch } from "@/lib/sap/format";
import { Btn, Card, errToast } from "@/components/sap/ui";

// DEVELOPMENT / TEST ONLY — the simulated payment gateway's "pay" page. The backend route it calls exists only when the simulator is
// enabled (never in production); in any other environment this page simply reports that the simulator is unavailable.
const { api } = SAP_PORTALS.student;
const OUTCOMES = [["success", "Pay successfully"], ["failed", "Fail the payment"], ["pending", "Leave pending"], ["cancelled", "Cancel"]] as const;

function Inner() {
  const params = useSearchParams();
  const router = useRouter();
  const ref = refFromSearch(params.toString());
  const [gone, setGone] = useState(false);
  const run = useMutation({
    mutationFn: async (outcome: string) => (await api.post(`/sap/student/dev/simulator/${encodeURIComponent(ref!)}/outcome`, { outcome })).data,
    onSuccess: () => router.push(`/sap/payments/return?ref=${encodeURIComponent(ref!)}`),
    onError: (e) => { if ((e as { response?: { status?: number } })?.response?.status === 404) setGone(true); else errToast(e, "The simulator rejected the request."); },
  });
  return (
    <div className="max-w-xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Payment simulator</h1>
      <Card>
        {gone || !ref ? <p className="text-gray-700">The payment simulator is not available here.</p> : (
          <>
            <p className="text-sm text-gray-700 mb-3">Development only. Choose how this simulated payment ends; the outcome is sent back as a signed callback and then verified by the server like a real one.</p>
            <div className="flex flex-wrap gap-2">{OUTCOMES.map(([o, l]) => <Btn key={o} tone={o === "success" ? "primary" : "secondary"} onClick={() => run.mutate(o)} disabled={run.isPending}>{l}</Btn>)}</div>
          </>
        )}
      </Card>
    </div>
  );
}

export default function Simulator() {
  return <Suspense fallback={<p className="text-gray-600">Loading…</p>}><Inner /></Suspense>;
}
