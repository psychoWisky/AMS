"use client";
import Link from "next/link";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { ADMISSION_STATUS_LABEL, CLEARANCE_STATUS_LABEL, fmtDate, fmtMoney, PAYMENT_STATUS_LABEL, uuidOrNull } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, inputCls, Modal, RemarkDialog, Table, td } from "@/components/sap/ui";

// SAP Administrator — admissions. The default queue is "paid, awaiting admission confirmation". CONFIRMING completes the admission and
// advances progression in one server transaction that re-checks clearance and the confirmed payment; payment confirmation never does.
const { api } = SAP_PORTALS.admin;

interface Row { id: string; status: string; student: { name: string; roll: string | null } | null; window: { name: string } | null; target_term: string | null; clearance_status: string | null; obligation: { total: string; currency: string; status: string } | null; applied_at: string; decision_remark: string | null; repeat_student?: boolean; repeat_placement_status?: string | null; standing?: { stage: string; state: string; f_count: number | null; f_limit: number | null; allowed: boolean } | null }
interface Detail extends Row { obligation_lines: { code: string; name: string; amount: string }[]; payments: { id: string; method: string; status: string; amount: string; ref: string }[]; reopen_count?: number; reopenings?: { seq: number; reopened_at: string; remark: string; rejected_at: string | null; rejection_remark: string | null }[] }

const FILTERS = ["awaiting_confirmation", "applied", "clearance_approved", "needs_review", "completed", "rejected", "cancelled", ""] as const;

function RepeatBadge() { return <span data-testid="repeat-badge" className="inline-block rounded-full bg-red-100 text-red-800 text-xs font-semibold px-2 py-0.5">Repeat Student</span>; }

export default function AdmissionsPage() {
  const [status, setStatus] = useState<string>("awaiting_confirmation");
  const [open, setOpen] = useState<string | null>(() => (typeof window === "undefined" ? null : uuidOrNull(new URLSearchParams(window.location.search).get("open"))));       // deep link: /sap/admin/admissions?open=<admission id> (only a well-formed UUID is used)
  const list = useQuery<{ total: number; items: Row[] }>({ queryKey: ["sap", "admin", "admissions", status], queryFn: async () => (await api.get("/sap/admin/admissions", { params: { status: status || undefined, limit: 100 } })).data });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Admissions</h1>
      <Card title="Admissions" actions={<select aria-label="Status" className={`${inputCls} !w-auto`} value={status} onChange={(e) => setStatus(e.target.value)}>{FILTERS.map((s) => <option key={s} value={s}>{s ? ADMISSION_STATUS_LABEL[s] : "All"}</option>)}</select>}>
        {list.data?.items.length ? (
          <Table head={["Student", "Window / term", "Clearance", "Fee", "Status", "Applied", ""]}>
            {list.data.items.map((r) => (
              <tr key={r.id} className="border-b border-gray-100">
                <td className={td}>{r.student?.name}{r.repeat_student && <span className="ml-1"><RepeatBadge /></span>}<div className="text-xs text-gray-500">{r.student?.roll}</div></td><td className={td}>{r.window?.name}<div className="text-xs text-gray-500">→ {r.target_term}</div></td>
                <td className={td}><Badge status={r.clearance_status} map={CLEARANCE_STATUS_LABEL} /></td><td className={td}>{r.obligation ? <>{fmtMoney(r.obligation.total, r.obligation.currency)} <Badge status={r.obligation.status} /></> : "—"}</td>
                <td className={td}><Badge status={r.status} map={ADMISSION_STATUS_LABEL} /></td><td className={td}>{fmtDate(r.applied_at)}</td><td className={td}><Btn onClick={() => setOpen(r.id)}>Open</Btn></td>
              </tr>
            ))}
          </Table>
        ) : <Empty>{list.isLoading ? "Loading…" : "No admissions in this state."}</Empty>}
      </Card>
      {open && <AdmissionModal id={open} onClose={() => setOpen(null)} />}
    </div>
  );
}

function AdmissionModal({ id, onClose }: { id: string; onClose: () => void }) {
  const qc = useQueryClient();
  const [dlg, setDlg] = useState<"reject" | "cancel" | "reopen" | "clearance" | null>(null);
  const d = useQuery<Detail>({ queryKey: ["sap", "admin", "admission", id], queryFn: async () => (await api.get(`/sap/admin/admissions/${id}`)).data });
  const refresh = () => qc.invalidateQueries({ queryKey: ["sap", "admin"] });
  const confirm = useMutation({
    mutationFn: async () => (await api.post(`/sap/admin/admissions/${id}/confirm`)).data as { already_confirmed: boolean },
    onSuccess: (r) => { toast.success(r.already_confirmed ? "Already confirmed." : "Admission confirmed and progression advanced."); refresh(); },
    onError: (e) => { errToast(e, "Could not confirm the admission."); refresh(); },
  });
  const reqs = useQuery<{ items: { id: string; kind: string; status: string; requested_at: string; decision_remark: string | null }[] }>({ queryKey: ["sap", "admin", "admission-finance", id], queryFn: async () => (await api.get("/sap/admin/finance-requests", { params: { admission_id: id, kind: "reopen_clearance", limit: 5 } })).data });
  const latestClearance = reqs.data?.items?.[0];
  const clearance = useMutation({ mutationFn: async (text: string) => (await api.post("/sap/admin/finance-requests", { kind: "reopen_clearance", admission_id: id, remark: text })).data, onSuccess: () => { toast.success("Sent to Finance & Accounts."); refresh(); }, onError: (e) => errToast(e, "Could not raise the request.") });
  const close = useMutation({
    mutationFn: async ({ verb, remark }: { verb: "reject" | "cancel" | "reopen"; remark: string }) => (await api.post(`/sap/admin/admissions/${id}/${verb}`, { remark })).data,
    onSuccess: () => { toast.success("Recorded."); refresh(); }, onError: (e) => errToast(e, "The action failed."),
  });
  const a = d.data;
  const terminal = a && ["completed", "rejected", "cancelled"].includes(a.status);
  return (
    <Modal title={a ? `Admission — ${a.student?.name}` : "Admission"} onClose={onClose} wide>
      {a && (
        <>
          <p className="text-sm mb-3"><Badge status={a.status} map={ADMISSION_STATUS_LABEL} /> · {a.window?.name} → {a.target_term}</p>
          {a.decision_remark && <p className="text-sm text-gray-700 mb-3">Remark: {a.decision_remark}</p>}
          {a.repeat_student && <p className="text-sm mb-2"><RepeatBadge /> <span className="text-gray-600">This is a repeat-semester placement{a.repeat_placement_status ? ` (${a.repeat_placement_status.replace(/_/g, " ")})` : ""}. It is not a repeat gradesheet.</span></p>}
          {a.standing && <p data-testid="standing-snapshot" className="text-sm mb-2 text-gray-700">Standing at {a.standing.stage === "confirm" ? "confirm" : a.standing.stage.replace(/_/g, " ")}: <b>{({ proceed: "Proceed", repeat: "Repeat", unavailable: "Unavailable", not_applicable: "Not applicable" } as Record<string, string>)[a.standing.state] ?? a.standing.state}</b>{a.standing.f_count != null && a.standing.f_limit != null ? `, ${a.standing.f_count} F of ${a.standing.f_limit}` : ""}</p>}
          <h4 className="font-semibold mb-1">Checks</h4>
          <ul className="text-sm mb-3 list-disc pl-5">
            <li>Clearance: <Badge status={a.clearance_status} map={CLEARANCE_STATUS_LABEL} /></li>
            <li>Fee: {a.obligation ? <>{fmtMoney(a.obligation.total, a.obligation.currency)} <Badge status={a.obligation.status} /></> : "not issued"}</li>
            <li>Payments: {a.payments.length ? a.payments.map((p) => <span key={p.id} className="mr-2"><Badge status={p.status} map={PAYMENT_STATUS_LABEL} /> {p.method}</span>) : "none"}</li>
          </ul>
          {a.obligation_lines.length > 0 && <Table head={["Fee component", "Amount"]}>{a.obligation_lines.map((l) => <tr key={l.code} className="border-b border-gray-100"><td className={td}>{l.name}</td><td className={td}>{fmtMoney(l.amount)}</td></tr>)}</Table>}
          {!terminal && (
            <div className="flex flex-wrap gap-2 mt-4">
              <Btn onClick={() => confirm.mutate()} disabled={a.status !== "awaiting_confirmation" && a.status !== "needs_review" || confirm.isPending} title="Re-checks clearance and the confirmed payment, then advances progression">Confirm admission</Btn>
              <Btn tone="danger" onClick={() => setDlg("reject")}>Reject</Btn>
              <Btn tone="secondary" onClick={() => setDlg("cancel")}>Cancel admission</Btn>
            </div>
          )}
          {(a.status === "rejected" || a.status === "cancelled") && (
            <div className="mt-4 border border-amber-300 bg-amber-50 rounded-xl p-3 text-sm">
              <p className="mb-2">This admission was {a.status}. A SAP Administrator may <b>reopen</b> it with a remark: the same admission continues (nothing is recreated, the fee and any payments are kept), the student is re-checked. The window does not need to be open. If a payment was confirmed, <b>Finance &amp; Accounts must clear every reopening first</b> (a fresh clearance each time); if that payment was refunded the student pays a new fee.</p>
              {a.payments.some((p) => p.status === "confirmed") && (
                <p className="mb-2">Finance clearance: {latestClearance ? <><Badge status={latestClearance.status} />{latestClearance.decision_remark ? ` — “${latestClearance.decision_remark}”` : ""}</> : "not requested"}
                  {(!latestClearance || ["consumed", "rejected", "withdrawn"].includes(latestClearance.status)) && <> <Btn tone="secondary" onClick={() => setDlg("clearance")}>Request Finance clearance</Btn></>}</p>
              )}
              <Btn onClick={() => setDlg("reopen")}>Reopen admission</Btn>
              {a.payments.filter((p) => p.status === "confirmed").map((p) => (
                <p key={p.id} className="mt-2">Refund: <Link className="underline text-[#0D6E6E]" href={`/sap/admin/payments?open=${p.id}`}>decide whether payment {p.ref} is refundable</Link> (a confirmed payment of a rejected admission; refunds are always in full).</p>
              ))}
            </div>
          )}
          {a.reopenings && a.reopenings.length > 0 && (<><h4 className="font-semibold mt-4 mb-1">Reopening history</h4><ul className="text-sm list-disc pl-5">{a.reopenings.map((r) => <li key={r.seq}>#{r.seq} {fmtDate(r.reopened_at)} — “{r.remark}” (rejection {fmtDate(r.rejected_at)}: “{r.rejection_remark ?? "—"}”)</li>)}</ul></>)}
          <p className="text-xs text-gray-500 mt-3">Rejecting after a confirmed payment never reverses the payment; any refund is a separate, later workflow.</p>
        </>
      )}
      {dlg === "clearance" && <RemarkDialog title="Ask Finance & Accounts to clear this reopening" prompt="Why should this paid, rejected admission be reopened? (Finance & Accounts decides; the clearance can be used once.)" confirmLabel="Send to Finance" onClose={() => setDlg(null)} onSubmit={(t) => clearance.mutateAsync(t)} />}
      {dlg && dlg !== "clearance" && <RemarkDialog title={dlg === "reject" ? "Reject admission" : dlg === "reopen" ? "Reopen admission" : "Cancel admission"} prompt={dlg === "reopen" ? "Why is this admission being reopened? (The window must be open and the student is re-validated; nothing is recreated.)" : "Remark"} confirmLabel={dlg === "reject" ? "Reject" : dlg === "reopen" ? "Reopen" : "Cancel admission"} onClose={() => setDlg(null)} onSubmit={(remark) => close.mutateAsync({ verb: dlg as "reject" | "cancel" | "reopen", remark })} />}
    </Modal>
  );
}
