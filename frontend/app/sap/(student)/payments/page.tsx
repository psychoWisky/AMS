"use client";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtDate, fmtMoney, PAYMENT_STATUS_LABEL } from "@/lib/sap/format";
import { Badge, Card, Empty, Table, td } from "@/components/sap/ui";

// SAP Student — transaction history (read-only; every status comes from the server).
const { api } = SAP_PORTALS.student;
interface Pay { id: string; ref: string; method: string; display_status: string; amount: string; currency: string; created_at: string; confirmed_at: string | null; message?: string | null; refund?: { status: "refunded" | "in_progress"; amount: string; completed_at: string | null } | null }

export default function MyPayments() {
  const q = useQuery<Pay[]>({ queryKey: ["sap", "student", "payments"], queryFn: async () => (await api.get("/sap/student/payments")).data });
  return (
    <div className="max-w-3xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">My payments</h1>
      <Card>
        {q.data?.length ? (
          <Table head={["Date", "Method", "Amount", "Status", "Reference", ""]}>
            {q.data.map((p) => (
              <tr key={p.id} className="border-b border-gray-100"><td className={td}>{fmtDate(p.created_at)}</td><td className={td}>{p.method}</td><td className={td}>{fmtMoney(p.amount, p.currency)}</td>
                <td className={td}><Badge status={p.display_status} map={PAYMENT_STATUS_LABEL} />{p.refund && <div className="mt-1"><Badge status={p.refund.status === "refunded" ? "confirmed" : "pending"} map={{ confirmed: "Refunded in full", pending: "Refund in progress" }} /></div>}{p.refund && p.message && <p className="text-xs text-gray-600 mt-1 max-w-xs">{p.message}</p>}</td><td className={`${td} text-xs`}>{p.ref}</td><td className={td}><Link className="text-[#0D6E6E] underline" href={`/sap/payments/return?ref=${encodeURIComponent(p.ref)}`}>Status</Link></td></tr>
            ))}
          </Table>
        ) : <Empty>{q.isLoading ? "Loading…" : "You have no payments yet."}</Empty>}
      </Card>
      <Link href="/sap/admission" className="text-sm text-[#0D6E6E] underline">Back to admission</Link>
    </div>
  );
}
