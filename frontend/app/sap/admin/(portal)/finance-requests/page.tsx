"use client";
import { useState } from "react";
import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtDate, fmtMoney } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, RemarkDialog, Table, td, Pager } from "@/components/sap/ui";

// SAP Administrator — Finance & Accounts requests. The administrator RAISES a request (from a payment or an admission); Finance & Accounts decides it;
// this queue shows every request with its decision and lets the administrator USE an approval — which is the existing action that consumes it exactly
// once (expire / cancel the payment, reopen the admission) — or withdraw a request that is still open. No approval rule lives here: the backend enforces
// that an approval is payment- / admission-bound, single-use and not stale, and refuses otherwise (the message is shown).
const { api } = SAP_PORTALS.admin;
const PAGE_SIZE = 25;                  // the list API pages with `limit` / `offset`; `total` is the number of matching records
const KIND: Record<string, string> = { reopen_clearance: "Reopening clearance", expiry_confirmation: "Manual expiry", cancellation_confirmation: "Manual cancellation" };
const STATUS: [string, string][] = [["pending", "Awaiting Finance"], ["approved", "Approved"], ["rejected", "Rejected"], ["consumed", "Used"], ["withdrawn", "Withdrawn"], ["", "All"]];

interface Req {
  id: string; kind: string; status: string; payment_id: string; admission_id: string | null; requested_at: string; request_remark: string | null; requested_by: { name: string } | null;
  decision: string | null; decision_remark: string | null; decided_at: string | null; decided_by: { name: string } | null; consumed_at: string | null;
  payment?: { id: string; ref: string; status: string; amount: string; currency: string; student: { name: string; roll: string | null } | null };
  admission?: { id: string; status: string; target_term: string | null; reopen_count: number } | null;
}
type Act = "withdraw" | "expire" | "cancel" | "reopen";
const ACT: Record<Act, { title: string; prompt: string; confirm: string }> = {
  withdraw: { title: "Withdraw request", prompt: "Why is this request being withdrawn?", confirm: "Withdraw" },
  expire: { title: "Expire payment with Finance confirmation", prompt: "Remark for the expiry (Finance & Accounts has confirmed it).", confirm: "Expire payment" },
  cancel: { title: "Cancel payment with Finance confirmation", prompt: "Remark for the cancellation (Finance & Accounts has confirmed it).", confirm: "Cancel payment" },
  reopen: { title: "Reopen admission with Finance clearance", prompt: "Why is this rejected admission being reopened? (The clearance is used once.)", confirm: "Reopen admission" },
};

export default function FinanceRequestsPage() {
  const qc = useQueryClient();
  const [status, setStatus] = useState("pending");
  const [kind, setKind] = useState("");
  const [page, setPage] = useState(0);
  const pickStatus = (k: string) => { setStatus(k); setPage(0); };            // a different filter always starts again at the first page
  const pickKind = (k: string) => { setKind(k); setPage(0); };
  const [dlg, setDlg] = useState<{ req: Req; act: Act } | null>(null);
  const q = useQuery({
    queryKey: ["sap", "admin", "finance-requests", status, kind, page],
    queryFn: async () => (await api.get("/sap/admin/finance-requests", { params: { status: status || undefined, kind: kind || undefined, limit: PAGE_SIZE, offset: page * PAGE_SIZE } })).data as { total: number; items: Req[] },
  });
  const run = useMutation({
    mutationFn: async ({ req, act, remark }: { req: Req; act: Act; remark: string }) => {
      if (act === "withdraw") return (await api.post(`/sap/admin/finance-requests/${req.id}/withdraw`, { remark })).data;
      if (act === "reopen") return (await api.post(`/sap/admin/admissions/${req.admission_id}/reopen`, { remark })).data;
      return (await api.post(`/sap/admin/payments/${req.payment_id}/close`, { action: act === "expire" ? "expire" : "cancel", remark, finance_request_id: req.id })).data;
    },
    onSuccess: (_d, v) => { toast.success(v.act === "withdraw" ? "Request withdrawn." : "Done."); qc.invalidateQueries({ queryKey: ["sap", "admin"] }); },
    onError: (e) => errToast(e, "The action could not be completed."),
  });
  const usable = (r: Req): Act | null => (r.status !== "approved" ? null : r.kind === "expiry_confirmation" ? "expire" : r.kind === "cancellation_confirmation" ? "cancel" : "reopen");
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-1">Finance &amp; Accounts requests</h1>
      <p className="text-sm text-gray-600 mb-4">Requests are raised from a payment (expiry, cancellation) or a rejected admission (reopening). Finance &amp; Accounts decides; an approval can be used once, only while the payment / admission is unchanged.</p>
      <div className="flex gap-2 mb-3 flex-wrap items-center">
        {STATUS.map(([k, l]) => (
          <button key={k} onClick={() => pickStatus(k)} className={`px-3 py-1.5 rounded-full text-sm ${status === k ? "bg-[#0D6E6E] text-white" : "bg-white border border-gray-300"}`}>{l}</button>
        ))}
        <select aria-label="Request kind" value={kind} onChange={(e) => pickKind(e.target.value)} className="ml-auto border border-gray-300 rounded-lg px-3 py-1.5 text-sm bg-white">
          <option value="">All kinds</option>
          {Object.entries(KIND).map(([k, l]) => <option key={k} value={k}>{l}</option>)}
        </select>
      </div>
      <Card>
        {q.isLoading ? <Empty>Loading…</Empty> : !q.data?.items.length ? (
          <div className="py-4 text-sm text-gray-600" data-testid="empty-page">
            {q.data && q.data.total > 0 ? <>This page is empty now ({q.data.total} in total). <Btn tone="secondary" onClick={() => setPage(Math.max(0, Math.ceil(q.data!.total / PAGE_SIZE) - 1))}>Go to the last page</Btn></> : "No requests."}
          </div>
        ) : (
          <Table head={["Kind", "Student", "Subject", "Raised", "Finance & Accounts", "Status", "Actions"]}>
            {q.data.items.map((r) => {
              const act = usable(r);
              return (
                <tr key={r.id} className="border-b border-gray-100" data-request-id={r.id}>
                  <td className={td}>{KIND[r.kind] ?? r.kind}</td>
                  <td className={td}>{r.payment?.student?.name ?? "—"}<br /><span className="text-xs text-gray-500">{r.payment?.student?.roll}</span></td>
                  <td className={td}>
                    {r.payment ? <>{fmtMoney(r.payment.amount, r.payment.currency)} · <Badge status={r.payment.status} /><br /><span className="text-xs text-gray-500">{r.payment.ref}</span></> : "—"}
                    {r.admission && <div className="text-xs text-gray-600">Admission: {r.admission.target_term} · <Badge status={r.admission.status} /></div>}
                  </td>
                  <td className={td}>{fmtDate(r.requested_at)}<br /><span className="text-xs text-gray-500">{r.requested_by?.name}</span><br /><span className="text-xs text-gray-600">“{r.request_remark}”</span></td>
                  <td className={td}>{r.decision ? <>{r.decision} · {fmtDate(r.decided_at)}<br /><span className="text-xs text-gray-600">{r.decided_by?.name}{r.decision_remark ? ` — “${r.decision_remark}”` : ""}</span></> : <span className="text-gray-500">Not decided yet</span>}</td>
                  <td className={td}><Badge status={r.status} /></td>
                  <td className={`${td} whitespace-nowrap`}>
                    <div className="flex flex-col gap-1 items-start">
                      {act && <Btn tone={act === "cancel" ? "danger" : "primary"} onClick={() => setDlg({ req: r, act })}>{ACT[act].confirm}</Btn>}
                      {["pending", "approved"].includes(r.status) && <Btn tone="secondary" onClick={() => setDlg({ req: r, act: "withdraw" })}>Withdraw</Btn>}
                      <Link className="text-xs text-[#0D6E6E] underline" href={`/sap/admin/payments?open=${r.payment_id}`}>Open payment</Link>
                      {r.admission_id && <Link className="text-xs text-[#0D6E6E] underline" href={`/sap/admin/admissions?open=${r.admission_id}`}>Open admission</Link>}
                    </div>
                  </td>
                </tr>
              );
            })}
          </Table>
        )}
        {q.data && <Pager page={page} pageSize={PAGE_SIZE} total={q.data.total} onPage={setPage} />}
      </Card>
      {dlg && <RemarkDialog title={ACT[dlg.act].title} prompt={ACT[dlg.act].prompt} confirmLabel={ACT[dlg.act].confirm} onClose={() => setDlg(null)} onSubmit={(remark) => run.mutateAsync({ req: dlg.req, act: dlg.act, remark })} />}
    </div>
  );
}
