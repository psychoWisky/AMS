"use client";
import { useState } from "react";
import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtDate, fmtMoney } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, Modal, RemarkDialog, Table, td, Pager } from "@/components/sap/ui";

// SAP Administrator — refunds. The administrator DECIDES ELIGIBILITY on the payment itself (a confirmed payment of a REJECTED admission; the decision is
// made from the payment screen, which this page links to) and may WITHDRAW an eligibility decision until Finance & Accounts has started the refund.
// Finance & Accounts alone initiates, checks and resolves a refund; this queue only shows where each refund stands. Refunds are always in full: there is
// no amount anywhere. The backend enforces every rule.
const { api } = SAP_PORTALS.admin;
const PAGE_SIZE = 25;                  // the list API pages with `limit` / `offset`; `total` is the number of matching records
const STATUS: [string, string][] = [["", "All"], ["eligible", "Waiting for Finance"], ["submitting", "Submitting"], ["unknown", "Outcome unknown"], ["succeeded", "Succeeded"], ["failed", "Failed"], ["withdrawn", "Withdrawn"]];
const NEXT: Record<string, string> = {
  eligible: "Waiting for Finance & Accounts to initiate the refund. You may withdraw your decision until it starts.",
  submitting: "Finance & Accounts has started the refund; the gateway has not answered yet.",
  unknown: "The gateway's answer could not be established. Finance & Accounts is checking it (it is never marked failed automatically and never sent again).",
  succeeded: "Refunded in full. The payment and the admission are unchanged; reopening the admission would need a new payment.",
  failed: "The gateway refused the refund. A new eligibility decision is needed before another attempt.",
  withdrawn: "The eligibility decision was withdrawn before Finance & Accounts started the refund.",
};

interface Refund {
  id: string; payment_id: string; status: string; amount: string; currency: string; reason: string; merc_refund_ref_no: string; is_simulated: boolean; eligible_remark: string | null;
  eligible_at: string | null; initiated_at: string | null; completed_at: string | null; resolution: string | null; resolution_remark: string | null; created_at: string;
  history: { from: string | null; to: string; actor_type: string; reason: string | null; at: string }[];
  payment: { ref: string; student: { name: string; roll: string | null } | null; admission: { id: string; status: string } | null };
}

export default function RefundsPage() {
  const qc = useQueryClient();
  const [status, setStatus] = useState("");
  const [page, setPage] = useState(0);
  const pickStatus = (k: string) => { setStatus(k); setPage(0); };            // a different filter always starts again at the first page
  const [open, setOpen] = useState<Refund | null>(null);
  const [withdraw, setWithdraw] = useState<Refund | null>(null);
  const q = useQuery({ queryKey: ["sap", "admin", "refunds", status, page], queryFn: async () => (await api.get("/sap/admin/refunds", { params: { status: status || undefined, limit: PAGE_SIZE, offset: page * PAGE_SIZE } })).data as { total: number; items: Refund[] } });
  const wd = useMutation({
    mutationFn: async ({ id, remark }: { id: string; remark: string }) => (await api.post(`/sap/admin/refunds/${id}/withdraw`, { remark })).data,
    onSuccess: () => { toast.success("Refund eligibility withdrawn."); qc.invalidateQueries({ queryKey: ["sap", "admin"] }); },
    onError: (e) => errToast(e, "The refund could not be withdrawn."),
  });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-1">Refunds</h1>
      <p className="text-sm text-gray-600 mb-4">To decide whether a payment is refundable, open the payment (a confirmed payment of a rejected admission) from <Link className="underline text-[#0D6E6E]" href="/sap/admin/payments">Payments</Link> or the admission. Refunds are always in full; Finance &amp; Accounts initiates them.</p>
      <div className="flex gap-2 mb-4 flex-wrap">
        {STATUS.map(([k, l]) => (
          <button key={k} onClick={() => pickStatus(k)} className={`px-3 py-1.5 rounded-full text-sm ${status === k ? "bg-[#0D6E6E] text-white" : "bg-white border border-gray-300"}`}>{l}</button>
        ))}
      </div>
      <Card>
        {q.isLoading ? <Empty>Loading…</Empty> : !q.data?.items.length ? (
          <div className="py-4 text-sm text-gray-600" data-testid="empty-page">
            {q.data && q.data.total > 0 ? <>This page is empty now ({q.data.total} in total). <Btn tone="secondary" onClick={() => setPage(Math.max(0, Math.ceil(q.data!.total / PAGE_SIZE) - 1))}>Go to the last page</Btn></> : "No refunds."}
          </div>
        ) : (
          <Table head={["Student", "Payment", "Amount (full)", "Decision", "Status", "Actions"]}>
            {q.data.items.map((r) => (
              <tr key={r.id} className="border-b border-gray-100" data-refund-id={r.id}>
                <td className={td}>{r.payment.student?.name}<br /><span className="text-xs text-gray-500">{r.payment.student?.roll}</span></td>
                <td className={td}>{r.payment.ref}</td>
                <td className={td}>{fmtMoney(r.amount, r.currency)}</td>
                <td className={td}>{fmtDate(r.eligible_at)}<br /><span className="text-xs text-gray-600">“{r.eligible_remark}”</span></td>
                <td className={td}><Badge status={r.status} /></td>
                <td className={`${td} whitespace-nowrap`}>
                  <div className="flex flex-col gap-1 items-start">
                    <Btn tone="secondary" onClick={() => setOpen(r)}>Details</Btn>
                    {r.status === "eligible" && <Btn tone="danger" onClick={() => setWithdraw(r)}>Withdraw</Btn>}
                    <Link className="text-xs text-[#0D6E6E] underline" href={`/sap/admin/payments?open=${r.payment_id}`}>Open payment</Link>
                  </div>
                </td>
              </tr>
            ))}
          </Table>
        )}
        {q.data && <Pager page={page} pageSize={PAGE_SIZE} total={q.data.total} onPage={setPage} />}
      </Card>
      {open && (
        <Modal title="Refund" onClose={() => setOpen(null)} wide>
          <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-2 text-sm mb-3">
            <div><dt className="text-gray-500">Student</dt><dd>{open.payment.student?.name} {open.payment.student?.roll ? `(${open.payment.student.roll})` : ""}</dd></div>
            <div><dt className="text-gray-500">Amount</dt><dd><b>{fmtMoney(open.amount, open.currency)}</b> — the full payment</dd></div>
            <div><dt className="text-gray-500">Status</dt><dd><Badge status={open.status} />{open.is_simulated && <span className="ml-2 text-xs text-amber-700">SIMULATED</span>}</dd></div>
            <div><dt className="text-gray-500">Merchant refund reference</dt><dd className="break-all text-xs">{open.merc_refund_ref_no}</dd></div>
            <div className="sm:col-span-2"><dt className="text-gray-500">What happens next</dt><dd>{NEXT[open.status] ?? ""}</dd></div>
            {open.resolution && <div className="sm:col-span-2"><dt className="text-gray-500">Finance &amp; Accounts resolution</dt><dd>{open.resolution.replace(/_/g, " ")} — {open.resolution_remark}</dd></div>}
          </dl>
          <h4 className="font-semibold text-sm mb-1">History</h4>
          <ul className="text-sm text-gray-700 mb-3">{open.history.map((h, i) => <li key={i}>{fmtDate(h.at)} — {h.to.replace(/_/g, " ")} ({h.actor_type}){h.reason ? `: ${h.reason}` : ""}</li>)}</ul>
          <div className="flex justify-end"><Btn tone="secondary" onClick={() => setOpen(null)}>Close</Btn></div>
        </Modal>
      )}
      {withdraw && <RemarkDialog title="Withdraw refund eligibility" prompt="Why is this refund no longer eligible? (Only possible before Finance & Accounts starts the refund.)" confirmLabel="Withdraw" onClose={() => setWithdraw(null)} onSubmit={(remark) => wd.mutateAsync({ id: withdraw.id, remark })} />}
    </div>
  );
}
