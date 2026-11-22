"use client";
import { Suspense } from "react";
import { useSearchParams } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtMoney, PAYMENT_STATUS_LABEL, refFromSearch } from "@/lib/sap/format";
import { Badge, Card } from "@/components/sap/ui";

// Where the payment gateway sends the browser back. SECURITY: this page trusts NOTHING in the URL except the opaque payment
// reference. Whatever the URL says about success or failure is ignored; the status shown is read from the SAP server, which
// verifies in-flight online payments with the gateway server-to-server. A payment is only "paid" after an administrator confirms it.
const { api } = SAP_PORTALS.student;
interface Pay { ref: string; method: string; status: string; display_status: string; amount: string; currency: string; latest_remark: string | null }

function Inner() {
  const params = useSearchParams();
  const ref = refFromSearch(params.toString());
  const q = useQuery<Pay>({
    queryKey: ["sap", "student", "payment-by-ref", ref], enabled: !!ref,
    queryFn: async () => (await api.get(`/sap/student/payments/by-ref/${encodeURIComponent(ref!)}`)).data,
    refetchInterval: (query) => (["created", "initiated", "pending"].includes(query.state.data?.status ?? "") ? 6000 : false),
  });
  const p = q.data;
  return (
    <div className="max-w-xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Payment status</h1>
      <Card>
        {!ref && <p className="text-gray-700">No payment reference was provided.</p>}
        {ref && q.isLoading && <p className="text-gray-600">Checking with the university&apos;s records…</p>}
        {ref && q.isError && <p className="text-red-700">This payment could not be found for your account.</p>}
        {p && (
          <>
            <p className="mb-2"><Badge status={p.display_status} map={PAYMENT_STATUS_LABEL} /></p>
            <p className="text-gray-800 mb-2">{fmtMoney(p.amount, p.currency)} · reference <span className="text-xs">{p.ref}</span></p>
            {["created", "initiated", "pending"].includes(p.status) && <p className="text-sm text-gray-600">Your payment is still being processed. This page refreshes automatically; you do not need to pay again.</p>}
            {p.status === "gateway_verified" && <p className="text-sm text-gray-700">The gateway has confirmed your payment to the university. It will count once an administrator confirms it.</p>}
            {p.status === "confirmed" && <p className="text-sm text-green-800">Your payment has been confirmed by the university. Your admission now awaits final confirmation.</p>}
            {["failed", "cancelled", "expired"].includes(p.status) && <p className="text-sm text-red-700">This payment did not go through. You can start a new payment from your admission page.</p>}
            {p.status === "needs_review" && <p className="text-sm text-amber-700">Your payment is being reviewed by an administrator.</p>}
          </>
        )}
      </Card>
      <Link href="/sap/admission" className="text-sm text-[#1F3A5F] underline">Back to my admission</Link>
    </div>
  );
}

export default function PaymentReturn() {
  return <Suspense fallback={<p className="text-gray-600">Loading…</p>}><Inner /></Suspense>;
}
