"use client";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { ATTEMPT_OUTCOME_LABEL, fmtDate, fmtMoney, PAYMENT_STATUS_LABEL } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, Modal, Table, td } from "@/components/sap/ui";

// SAP Finance & Accounts — read-only view of payments, their gateway verification, refunds and Finance requests. No evidence files, clearance
// forms or admission-management data are shown here (the backend does not return them to this portal).
const { api } = SAP_PORTALS.finance;

interface Row { id: string; ref: string; method: string; status: string; amount: string; currency: string; gateway: string | null; is_simulated: boolean; student: { name: string; roll: string | null } | null; created_at: string; refund: { status: string } | null }
interface Detail extends Row {
  gateway_txn_ref: string | null; confirmed_at: string | null; gateway_last_status: string | null; gateway_last_checked_at: string | null; review_reason: string | null;
  history: { to: string; actor_type: string; reason: string | null; at: string }[];
  gateway_attempts: { kind: string; outcome: string; at: string }[];
  refunds: { id: string; status: string; amount: string; currency: string }[];
  finance_requests: { id: string; kind: string; status: string; requested_at: string }[];
}

export default function FinancePayments() {
  const [status, setStatus] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const q = useQuery({ queryKey: ["sap", "finance", "payments", status], queryFn: async () => (await api.get("/sap/finance/payments", { params: { status: status || undefined } })).data as { total: number; items: Row[] } });
  const d = useQuery({ queryKey: ["sap", "finance", "payment", open], enabled: !!open, queryFn: async () => (await api.get(`/sap/finance/payments/${open}`)).data as Detail });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Payments</h1>
      <div className="flex gap-2 mb-4 flex-wrap">
        {[["", "All"], ["confirmed", "Confirmed"], ["pending", "Pending"], ["needs_review", "Held for review"], ["expired", "Expired"]].map(([k, l]) => (
          <button key={k} onClick={() => setStatus(k)} className={`px-3 py-1.5 rounded-full text-sm ${status === k ? "bg-[#0D6E6E] text-white" : "bg-white border border-gray-300"}`}>{l}</button>
        ))}
      </div>
      <Card>
        {q.isLoading ? <Empty>Loading…</Empty> : !q.data?.items.length ? <Empty>No payments.</Empty> : (
          <Table head={["Student", "Reference", "Method", "Amount", "Status", "Refund", ""]}>
            {q.data.items.map((p) => (
              <tr key={p.id} className="border-b border-gray-100">
                <td className={td}>{p.student?.name}<br /><span className="text-xs text-gray-500">{p.student?.roll}</span></td>
                <td className={td}>{p.ref}</td><td className={td}>{p.method}</td><td className={td}>{fmtMoney(p.amount, p.currency)}</td>
                <td className={td}><Badge status={p.status} map={PAYMENT_STATUS_LABEL} /></td>
                <td className={td}>{p.refund ? <Badge status={p.refund.status} /> : "—"}</td>
                <td className={td}><Btn tone="secondary" onClick={() => setOpen(p.id)}>Open</Btn></td>
              </tr>
            ))}
          </Table>
        )}
      </Card>
      {open && (
        <Modal title="Payment" onClose={() => setOpen(null)} wide>
          {!d.data ? <Empty>Loading…</Empty> : (
            <div className="text-sm space-y-3">
              <p>{d.data.student?.name} · {fmtMoney(d.data.amount, d.data.currency)} · <Badge status={d.data.status} map={PAYMENT_STATUS_LABEL} /> · {d.data.ref}</p>
              <p className="text-gray-600">Gateway transaction: {d.data.gateway_txn_ref ?? "—"} · last gateway status: {d.data.gateway_last_status ?? "—"} {d.data.gateway_last_checked_at ? `(${fmtDate(d.data.gateway_last_checked_at)})` : ""}</p>
              <div><h4 className="font-semibold">History</h4><ul>{d.data.history.map((h, i) => <li key={i}>{fmtDate(h.at)} — {h.to.replace(/_/g, " ")} ({h.actor_type}){h.reason ? `: ${h.reason}` : ""}</li>)}</ul></div>
              <div><h4 className="font-semibold">Gateway calls</h4><ul>{d.data.gateway_attempts.map((a, i) => <li key={i}>{fmtDate(a.at)} — {a.kind.replace(/_/g, " ")}: {ATTEMPT_OUTCOME_LABEL[a.outcome] ?? a.outcome}</li>)}</ul></div>
              <div><h4 className="font-semibold">Refunds</h4>{d.data.refunds.length ? <ul>{d.data.refunds.map((r) => <li key={r.id}>{fmtMoney(r.amount, r.currency)} — <Badge status={r.status} /></li>)}</ul> : <Empty>None.</Empty>}</div>
              <div><h4 className="font-semibold">Finance requests</h4>{d.data.finance_requests.length ? <ul>{d.data.finance_requests.map((r) => <li key={r.id}>{r.kind.replace(/_/g, " ")} — <Badge status={r.status} /> ({fmtDate(r.requested_at)})</li>)}</ul> : <Empty>None.</Empty>}</div>
            </div>
          )}
        </Modal>
      )}
    </div>
  );
}
