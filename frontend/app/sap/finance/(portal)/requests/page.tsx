"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { ATTEMPT_OUTCOME_LABEL, fmtDate, fmtMoney } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, Field, inputCls, Modal, Table, td } from "@/components/sap/ui";

// SAP Finance & Accounts — requests raised by the SAP Administrator (reopening clearance, manual expiry, manual cancellation of an unresolved online
// payment). The decision screen loads `/sap/finance/requests/{id}` and shows everything needed to decide: the student, programme, batch, term,
// admission and rejection / reopening history, clearance STATUS (never the uploaded files), fee lines, payment history, gateway verification and
// attempts, refunds and earlier Finance requests. Finance explicitly APPROVES or REJECTS; the decision is immutable, bound to the state shown here,
// and an approval is consumed once by the action it authorises. The remark is optional (an open AVFU decision).
const { api } = SAP_PORTALS.finance;
const KIND: Record<string, string> = { reopen_clearance: "Reopening clearance", expiry_confirmation: "Manual expiry confirmation", cancellation_confirmation: "Manual cancellation confirmation" };

interface Person { name: string; roll: string | null }
interface Req {
  id: string; kind: string; status: string; requested_at: string; request_remark: string | null; decision: string | null; decision_remark: string | null; decided_at: string | null;
  requested_by: { name: string } | null; consumed_at: string | null;
  payment?: { id: string; ref: string; method: string; status: string; amount: string; currency: string; gateway: string | null; gateway_last_status: string | null; gateway_last_checked_at: string | null; student: Person | null; refund: { status: string } | null };
  admission?: { status: string; target_term: string | null; rejected_at: string | null; rejection_remark: string | null; reopen_count: number; programme: string | null; batch: string | null; clearance_status: string | null } | null;
}
interface Detail extends Req {
  payment_detail: {
    history: { to: string; actor_type: string; reason: string | null; at: string }[];
    verifications: { status_query_status: string; gateway_amount: string | null; outcome: string; verified_at: string }[];
    gateway_attempts: { kind: string; outcome: string; at: string }[];
    refunds: { id: string; status: string; amount: string; currency: string; eligible_remark: string | null; resolution_remark: string | null }[];
  };
  context: {
    fee_lines: { code: string; name: string; amount: string }[];
    reopenings: { seq: number; reopened_at: string; remark: string; rejected_at: string | null; rejection_remark: string | null }[];
    prior_requests: { id: string; kind: string; status: string; requested_at: string; request_remark: string | null; decision: string | null; decision_remark: string | null }[];
  };
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return <div className="mb-3"><h4 className="font-semibold text-sm mb-1">{title}</h4><div className="text-sm text-gray-800">{children}</div></div>;
}

function Context({ id }: { id: string }) {
  const q = useQuery({ queryKey: ["sap", "finance", "request", id], queryFn: async () => (await api.get(`/sap/finance/requests/${id}`)).data as Detail });
  if (q.isLoading) return <Empty>Loading the details…</Empty>;
  if (q.isError || !q.data) return <p className="text-red-700 text-sm">The details could not be loaded. Do not decide until they can be seen.</p>;
  const d = q.data, a = d.admission, p = d.payment, pd = d.payment_detail;
  return (
    <>
      <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-6 gap-y-2 text-sm mb-3">
        <div><dt className="text-gray-500">Student</dt><dd>{p?.student?.name} {p?.student?.roll ? `(${p.student.roll})` : ""}</dd></div>
        <div><dt className="text-gray-500">Programme / batch / term</dt><dd>{a ? `${a.programme ?? "—"} · ${a.batch ?? "—"} · ${a.target_term ?? "—"}` : "—"}</dd></div>
        {a && <div><dt className="text-gray-500">Admission</dt><dd><Badge status={a.status} /> · reopened {a.reopen_count}× · clearance: {a.clearance_status ? a.clearance_status.replace(/_/g, " ") : "none"}</dd></div>}
        <div><dt className="text-gray-500">Payment</dt><dd>{p && fmtMoney(p.amount, p.currency)} · {p?.ref} · <Badge status={p?.status} /></dd></div>
        {a?.rejection_remark && <div className="sm:col-span-2"><dt className="text-gray-500">Rejection remark ({fmtDate(a.rejected_at)})</dt><dd>{a.rejection_remark}</dd></div>}
        <div className="sm:col-span-2"><dt className="text-gray-500">SAP Administrator&apos;s remark ({d.requested_by?.name}, {fmtDate(d.requested_at)})</dt><dd>{d.request_remark}</dd></div>
        {d.decision && <div className="sm:col-span-2"><dt className="text-gray-500">Decision ({d.decision}, {fmtDate(d.decided_at)})</dt><dd>{d.decision_remark ?? "no remark"}</dd></div>}
      </dl>
      {d.context.fee_lines.length > 0 && <Section title="Fee lines"><ul>{d.context.fee_lines.map((l) => <li key={l.code}>{l.name} — {fmtMoney(l.amount)}</li>)}</ul></Section>}
      <Section title="Payment history"><ul>{pd.history.map((h, i) => <li key={i}>{fmtDate(h.at)} — {h.to.replace(/_/g, " ")} ({h.actor_type}){h.reason ? `: ${h.reason}` : ""}</li>)}</ul></Section>
      <Section title="Gateway verification">
        {pd.verifications.length ? <ul>{pd.verifications.map((v, i) => <li key={i}>{fmtDate(v.verified_at)} — gateway said {v.status_query_status}{v.gateway_amount ? ` (${fmtMoney(v.gateway_amount)})` : ""} → {v.outcome}</li>)}</ul> : <Empty>No verification recorded.</Empty>}
        <p className="text-xs text-gray-500 mt-1">Last status: {p?.gateway_last_status ?? "nothing yet"} {p?.gateway_last_checked_at ? `(${fmtDate(p.gateway_last_checked_at)})` : ""}</p>
        {pd.gateway_attempts.length > 0 && <ul className="mt-1 text-xs text-gray-600">{pd.gateway_attempts.slice(0, 8).map((x, i) => <li key={i}>{fmtDate(x.at)} — {x.kind.replace(/_/g, " ")}: {ATTEMPT_OUTCOME_LABEL[x.outcome] ?? x.outcome}</li>)}</ul>}
      </Section>
      <Section title="Refunds">{pd.refunds.length ? <ul>{pd.refunds.map((r) => <li key={r.id}>{fmtMoney(r.amount, r.currency)} — <Badge status={r.status} /> {r.eligible_remark ? `· “${r.eligible_remark}”` : ""}</li>)}</ul> : <Empty>No refund for this payment.</Empty>}</Section>
      {d.context.reopenings.length > 0 && <Section title="Earlier reopenings"><ul>{d.context.reopenings.map((r) => <li key={r.seq}>#{r.seq} {fmtDate(r.reopened_at)} — “{r.remark}” (rejected {fmtDate(r.rejected_at)}: “{r.rejection_remark ?? "—"}”)</li>)}</ul></Section>}
      {d.context.prior_requests.length > 0 && <Section title="Earlier Finance requests"><ul>{d.context.prior_requests.map((r) => <li key={r.id}>{KIND[r.kind] ?? r.kind} — <Badge status={r.status} /> {fmtDate(r.requested_at)}{r.decision_remark ? ` · “${r.decision_remark}”` : ""}</li>)}</ul></Section>}
    </>
  );
}

export default function RequestsPage() {
  const qc = useQueryClient();
  const [status, setStatus] = useState("pending");
  const [open, setOpen] = useState<Req | null>(null);
  const [remark, setRemark] = useState("");
  const q = useQuery({ queryKey: ["sap", "finance", "requests", status], queryFn: async () => (await api.get("/sap/finance/requests", { params: { status: status || undefined } })).data as { total: number; items: Req[] } });
  const decide = useMutation({
    mutationFn: async (v: { id: string; decision: "approve" | "reject" }) => (await api.post(`/sap/finance/requests/${v.id}/decision`, { decision: v.decision, remark: remark.trim() || null })).data,
    onSuccess: (_d, v) => { toast.success(v.decision === "approve" ? "Approved." : "Rejected."); setOpen(null); setRemark(""); qc.invalidateQueries({ queryKey: ["sap", "finance"] }); },
    onError: (e) => errToast(e, "The decision could not be recorded."),
  });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Requests</h1>
      <div className="flex gap-2 mb-4 flex-wrap">
        {[["pending", "Awaiting decision"], ["approved", "Approved"], ["rejected", "Rejected"], ["consumed", "Used"], ["", "All"]].map(([k, l]) => (
          <button key={k} onClick={() => setStatus(k)} className={`px-3 py-1.5 rounded-full text-sm ${status === k ? "bg-[#0D6E6E] text-white" : "bg-white border border-gray-300"}`}>{l}</button>
        ))}
      </div>
      <Card>
        {q.isLoading ? <Empty>Loading…</Empty> : !q.data?.items.length ? <Empty>No requests.</Empty> : (
          <Table head={["Kind", "Student", "Payment", "Raised", "Status", ""]}>
            {q.data.items.map((r) => (
              <tr key={r.id} className="border-b border-gray-100">
                <td className={td}>{KIND[r.kind] ?? r.kind}</td>
                <td className={td}>{r.payment?.student?.name ?? "—"}<br /><span className="text-xs text-gray-500">{r.payment?.student?.roll}</span></td>
                <td className={td}>{r.payment ? <>{fmtMoney(r.payment.amount, r.payment.currency)}<br /><span className="text-xs text-gray-500">{r.payment.ref}</span></> : "—"}</td>
                <td className={td}>{fmtDate(r.requested_at)}<br /><span className="text-xs text-gray-500">{r.requested_by?.name}</span></td>
                <td className={td}><Badge status={r.status} /></td>
                <td className={td}><Btn tone="secondary" onClick={() => { setOpen(r); setRemark(""); }}>{r.status === "pending" ? "Review" : "View"}</Btn></td>
              </tr>
            ))}
          </Table>
        )}
      </Card>
      {open && (
        <Modal title={KIND[open.kind] ?? open.kind} onClose={() => setOpen(null)} wide>
          <Context id={open.id} />
          {open.kind === "reopen_clearance"
            ? <p className="text-sm bg-amber-50 border border-amber-200 rounded-lg p-3 mb-3">Approving clears the SAP Administrator to reopen this rejected admission <strong>once</strong>. It becomes unusable if the payment, any refund or the admission changes before it is used.</p>
            : <p className="text-sm bg-amber-50 border border-amber-200 rounded-lg p-3 mb-3">Approving confirms that the payment <strong>should be {open.kind === "cancellation_confirmation" ? "cancelled" : "treated as expired"}</strong>. If the gateway later reports success, the payment is still held for review — it is never silently credited. Check the gateway first if you are unsure.</p>}
          {open.status === "pending" ? (
            <>
              <Field label="Remark (optional)"><textarea className={inputCls} rows={3} value={remark} onChange={(e) => setRemark(e.target.value)} /></Field>
              <div className="flex justify-end gap-2">
                <Btn tone="secondary" onClick={() => setOpen(null)}>Cancel</Btn>
                <Btn tone="danger" disabled={decide.isPending} onClick={() => decide.mutate({ id: open.id, decision: "reject" })}>Reject</Btn>
                <Btn disabled={decide.isPending} onClick={() => decide.mutate({ id: open.id, decision: "approve" })}>Approve</Btn>
              </div>
            </>
          ) : <div className="flex justify-end"><Btn tone="secondary" onClick={() => setOpen(null)}>Close</Btn></div>}
        </Modal>
      )}
    </div>
  );
}
