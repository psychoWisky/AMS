"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtDate, fmtMoney } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, Field, inputCls, Modal, Table, td } from "@/components/sap/ui";

// SAP Finance & Accounts — refunds. The SAP Administrator decides ELIGIBILITY; only Finance initiates. Refunds are always FULL: there is no amount
// field anywhere. A doubtful outcome is `unknown` (never failed): Finance asks the gateway to retrieve it, or — only when the gateway cannot say —
// resolves it with a mandatory remark and an attestation that it was verified with the gateway provider. Initiate is never retried automatically.
const { api } = SAP_PORTALS.finance;

interface Refund {
  id: string; payment_id: string; status: string; amount: string; currency: string; reason: string; merc_refund_ref_no: string; is_simulated: boolean; eligible_remark: string | null;
  eligible_at: string | null; initiated_at: string | null; completed_at: string | null; last_checked_at: string | null; resolution: string | null; resolution_remark: string | null;
  history: { from: string | null; to: string; actor_type: string; reason: string | null; at: string }[];
  payment: { ref: string; student: { name: string; roll: string | null } | null; gateway_txn_ref: string | null; admission: { status: string } | null };
}
const REASON: Record<string, string> = { admission_rejected: "Admission rejected", duplicate_payment: "Duplicate payment", late_success: "Late success", other: "Other" };

export default function RefundsPage() {
  const qc = useQueryClient();
  const [status, setStatus] = useState("");
  const [open, setOpen] = useState<Refund | null>(null);
  const [resolving, setResolving] = useState(false);
  const [resolution, setResolution] = useState("confirmed_refunded");
  const [remark, setRemark] = useState("");
  const [attested, setAttested] = useState(false);
  const q = useQuery({ queryKey: ["sap", "finance", "refunds", status], queryFn: async () => (await api.get("/sap/finance/refunds", { params: { status: status || undefined } })).data as { total: number; items: Refund[] } });
  const done = (msg: string) => () => { toast.success(msg); setOpen(null); setResolving(false); setRemark(""); setAttested(false); qc.invalidateQueries({ queryKey: ["sap", "finance"] }); };
  const initiate = useMutation({ mutationFn: async (id: string) => (await api.post(`/sap/finance/refunds/${id}/initiate`)).data, onSuccess: done("Refund submitted — see its status."), onError: (e) => { errToast(e, "The refund could not be initiated."); qc.invalidateQueries({ queryKey: ["sap", "finance"] }); } });
  const check = useMutation({ mutationFn: async (id: string) => (await api.post(`/sap/finance/refunds/${id}/check`)).data, onSuccess: done("Gateway asked."), onError: (e) => errToast(e, "The gateway could not be reached; nothing changed.") });
  const resolve = useMutation({
    mutationFn: async (id: string) => (await api.post(`/sap/finance/refunds/${id}/resolve`, { resolution, remark: remark.trim(), verified_with_gateway_provider: attested })).data,
    onSuccess: done("Refund resolved."), onError: (e) => errToast(e, "The refund could not be resolved."),
  });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Refunds</h1>
      <div className="flex gap-2 mb-4 flex-wrap">
        {[["", "All"], ["eligible", "Awaiting initiation"], ["submitting", "Submitting"], ["unknown", "Unknown outcome"], ["succeeded", "Succeeded"], ["failed", "Failed"], ["withdrawn", "Withdrawn"]].map(([k, l]) => (
          <button key={k} onClick={() => setStatus(k)} className={`px-3 py-1.5 rounded-full text-sm ${status === k ? "bg-[#0D6E6E] text-white" : "bg-white border border-gray-300"}`}>{l}</button>
        ))}
      </div>
      <Card>
        {q.isLoading ? <Empty>Loading…</Empty> : !q.data?.items.length ? <Empty>No refunds.</Empty> : (
          <Table head={["Student", "Payment", "Amount (full)", "Reason", "Status", ""]}>
            {q.data.items.map((r) => (
              <tr key={r.id} className="border-b border-gray-100">
                <td className={td}>{r.payment.student?.name}<br /><span className="text-xs text-gray-500">{r.payment.student?.roll}</span></td>
                <td className={td}>{r.payment.ref}</td>
                <td className={td}>{fmtMoney(r.amount, r.currency)}</td>
                <td className={td}>{REASON[r.reason] ?? r.reason}</td>
                <td className={td}><Badge status={r.status} /></td>
                <td className={td}><Btn tone="secondary" onClick={() => setOpen(r)}>Open</Btn></td>
              </tr>
            ))}
          </Table>
        )}
      </Card>
      {open && (
        <Modal title="Refund" onClose={() => { setOpen(null); setResolving(false); }} wide>
          <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-2 text-sm mb-4">
            <div><dt className="text-gray-500">Student</dt><dd>{open.payment.student?.name} {open.payment.student?.roll ? `(${open.payment.student.roll})` : ""}</dd></div>
            <div><dt className="text-gray-500">Refund amount</dt><dd><strong>{fmtMoney(open.amount, open.currency)}</strong> — the full payment</dd></div>
            <div><dt className="text-gray-500">Merchant refund reference</dt><dd className="break-all">{open.merc_refund_ref_no}</dd></div>
            <div><dt className="text-gray-500">Status</dt><dd><Badge status={open.status} /> {open.is_simulated && <span className="text-xs text-gray-500">(simulated gateway)</span>}</dd></div>
            <div className="sm:col-span-2"><dt className="text-gray-500">SAP Administrator&apos;s eligibility remark</dt><dd>{open.eligible_remark}</dd></div>
            {open.resolution && <div className="sm:col-span-2"><dt className="text-gray-500">Resolution</dt><dd>{open.resolution.replace(/_/g, " ")} — {open.resolution_remark}</dd></div>}
          </dl>
          <h4 className="font-semibold text-sm mb-1">History</h4>
          <ul className="text-sm text-gray-700 mb-4">{open.history.map((h, i) => <li key={i}>{fmtDate(h.at)} — {h.to.replace(/_/g, " ")} ({h.actor_type}){h.reason ? `: ${h.reason}` : ""}</li>)}</ul>
          {open.status === "eligible" && (
            <div className="flex justify-end gap-2">
              <Btn tone="secondary" onClick={() => setOpen(null)}>Close</Btn>
              <Btn disabled={initiate.isPending} onClick={() => initiate.mutate(open.id)}>Initiate full refund</Btn>
            </div>
          )}
          {open.status === "unknown" && !resolving && (
            <>
              <p className="text-sm bg-amber-50 border border-amber-200 rounded-lg p-3 mb-3">The outcome of this refund could not be established. It has <strong>not</strong> been marked failed and the request will <strong>not</strong> be sent again. Ask the gateway first; resolve manually only when it cannot answer.</p>
              <div className="flex justify-end gap-2">
                <Btn tone="secondary" onClick={() => setOpen(null)}>Close</Btn>
                <Btn tone="secondary" onClick={() => setResolving(true)}>Resolve manually…</Btn>
                <Btn disabled={check.isPending} onClick={() => check.mutate(open.id)}>Ask the gateway (Retrieve Refund)</Btn>
              </div>
            </>
          )}
          {open.status === "unknown" && resolving && (
            <>
              <Field label="Outcome verified with the gateway provider">
                <select className={inputCls} value={resolution} onChange={(e) => setResolution(e.target.value)}>
                  <option value="confirmed_refunded">The refund WAS made</option>
                  <option value="confirmed_not_created">The refund was NOT created</option>
                </select>
              </Field>
              <Field label="Remark (required)"><textarea className={inputCls} rows={3} value={remark} onChange={(e) => setRemark(e.target.value)} /></Field>
              <label className="flex items-start gap-2 text-sm mb-3"><input type="checkbox" checked={attested} onChange={(e) => setAttested(e.target.checked)} className="mt-1" /> I verified this outcome with the payment gateway provider (for example in its merchant dashboard).</label>
              <div className="flex justify-end gap-2">
                <Btn tone="secondary" onClick={() => setResolving(false)}>Back</Btn>
                <Btn disabled={!remark.trim() || !attested || resolve.isPending} onClick={() => resolve.mutate(open.id)}>Record resolution</Btn>
              </div>
            </>
          )}
          {!["eligible", "unknown"].includes(open.status) && <div className="flex justify-end"><Btn tone="secondary" onClick={() => setOpen(null)}>Close</Btn></div>}
        </Modal>
      )}
    </div>
  );
}
