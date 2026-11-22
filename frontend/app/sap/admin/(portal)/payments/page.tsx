"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtDate, fmtMoney, PAYMENT_STATUS_LABEL } from "@/lib/sap/format";
import { Badge, Btn, Card, downloadFile, Empty, errToast, Field, inputCls, Modal, RemarkDialog, Table, td } from "@/components/sap/ui";

// SAP Administrator — payments. ONLINE: the server verifies authoritatively (gateway_verified); only THIS page's "Confirm payment"
// confirms it. OFFLINE: "Verify against records and confirm" is ONE action; returning proof needs a remark and is not a failed payment.
const { api } = SAP_PORTALS.admin;

interface Row { id: string; ref: string; method: string; status: string; amount: string; currency: string; gateway: string | null; is_simulated: boolean; student: { name: string; roll: string | null } | null; created_at: string; expires_at?: string | null }
interface Detail extends Row {
  gateway_txn_ref: string | null; verified_at: string | null; confirmed_at: string | null;
  history: { from: string | null; to: string; actor_type: string; reason: string | null; at: string }[];
  events: { id: string; source: string; kind: string; signature_state: string; outcome: string | null; raw_body_sha256: string | null; received_at: string }[];
  verifications: { id: string; signature_valid: boolean | null; status_query_status: string; status_query_at: string; gateway_txn_ref: string | null; gateway_amount: string | null; gateway_currency: string | null; raw_response_sha256: string | null; outcome: string }[];
  evidence: { id: string; version: number; declared_reference: string | null; student_note: string | null; submitted_at: string; file: { id: string; name: string; sha256: string }; review: { decision: string; remark: string | null; reviewed_at: string; verified_against_records: boolean } | null }[];
  confirmation: { confirmed_by: string; confirmed_at: string; basis: string; remark: string | null } | null;
}

const QUEUES = [
  ["gateway_verified", "Online — awaiting confirmation"], ["awaiting_offline_review", "Offline — evidence to review"], ["needs_review", "Held for review"],
  ["confirmed", "Confirmed"], ["", "All payments"],
] as const;

export default function PaymentsPage() {
  const [queue, setQueue] = useState<string>("gateway_verified");
  const [open, setOpen] = useState<string | null>(null);
  const list = useQuery<{ total: number; items: Row[] }>({ queryKey: ["sap", "admin", "payments", queue], queryFn: async () => (await api.get("/sap/admin/payments", { params: { status: queue || undefined, limit: 100 } })).data });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Payments</h1>
      <div className="flex flex-wrap gap-2 mb-4">{QUEUES.map(([v, l]) => <Btn key={v} tone={queue === v ? "primary" : "secondary"} onClick={() => setQueue(v)}>{l}</Btn>)}</div>
      <Card title={QUEUES.find(([v]) => v === queue)?.[1]}>
        {list.data?.items.length ? (
          <Table head={["Student", "Method", "Amount", "Status", "Reference", "Created", ""]}>
            {list.data.items.map((p) => (
              <tr key={p.id} className="border-b border-gray-100">
                <td className={td}>{p.student?.name}<div className="text-xs text-gray-500">{p.student?.roll}</div></td><td className={td}>{p.method}{p.is_simulated ? <span className="ml-1 text-xs text-amber-700">(simulated)</span> : null}</td>
                <td className={td}>{fmtMoney(p.amount, p.currency)}</td><td className={td}><Badge status={p.status} map={PAYMENT_STATUS_LABEL} /></td><td className={`${td} text-xs`}>{p.ref}</td><td className={td}>{fmtDate(p.created_at)}{p.expires_at && ["created", "initiated", "pending"].includes(p.status) ? <div className="text-xs text-gray-500">expires {fmtDate(p.expires_at)}</div> : null}</td>
                <td className={td}><Btn onClick={() => setOpen(p.id)}>Open</Btn></td>
              </tr>
            ))}
          </Table>
        ) : <Empty>{list.isLoading ? "Loading…" : "Nothing in this queue."}</Empty>}
      </Card>
      {open && <PaymentModal id={open} onClose={() => setOpen(null)} />}
    </div>
  );
}

function PaymentModal({ id, onClose }: { id: string; onClose: () => void }) {
  const qc = useQueryClient();
  const [dlg, setDlg] = useState<"return" | "reject" | "resolve-fail" | "resolve-cancel" | "resolve-reinstate" | "close-expire" | "close-cancel" | null>(null);
  const [attest, setAttest] = useState(false);
  const [remark, setRemark] = useState("");
  const d = useQuery<Detail>({ queryKey: ["sap", "admin", "payment", id], queryFn: async () => (await api.get(`/sap/admin/payments/${id}`)).data });
  const refresh = () => qc.invalidateQueries({ queryKey: ["sap", "admin"] });
  const confirmOnline = useMutation({ mutationFn: async () => (await api.post(`/sap/admin/payments/${id}/confirm`, { remark: remark || null })).data, onSuccess: () => { toast.success("Payment confirmed."); refresh(); }, onError: (e) => errToast(e, "Could not confirm the payment.") });
  const review = useMutation({
    mutationFn: async ({ decision, text }: { decision: "confirm" | "return" | "reject"; text?: string }) => (await api.post(`/sap/admin/payments/${id}/offline-review`, { decision, remark: text ?? (remark || null), verified_against_records: attest })).data,
    onSuccess: (_r, v) => { toast.success(v.decision === "confirm" ? "Verified and confirmed." : "Recorded."); refresh(); }, onError: (e) => errToast(e, "The action failed."),
  });
  const reverify = useMutation({ mutationFn: async () => (await api.post(`/sap/admin/payments/${id}/reverify`)).data, onSuccess: () => { toast.success("Gateway queried."); refresh(); }, onError: (e) => errToast(e, "The gateway could not be queried.") });
  const close = useMutation({ mutationFn: async ({ action, text }: { action: "expire" | "cancel"; text: string }) => (await api.post(`/sap/admin/payments/${id}/close`, { action, remark: text })).data, onSuccess: () => { toast.success("Payment closed."); refresh(); }, onError: (e) => errToast(e, "Could not close the payment.") });
  const resolve = useMutation({ mutationFn: async ({ decision, text }: { decision: string; text: string }) => (await api.post(`/sap/admin/payments/${id}/resolve-review`, { decision, remark: text })).data, onSuccess: () => { toast.success("Resolved."); refresh(); }, onError: (e) => errToast(e, "Could not resolve.") });
  const p = d.data;
  return (
    <Modal title={p ? `${p.method === "online" ? "Online" : "Offline"} payment — ${p.student?.name}` : "Payment"} onClose={onClose} wide>
      {p && (
        <>
          <p className="text-sm mb-3"><Badge status={p.status} map={PAYMENT_STATUS_LABEL} /> · {fmtMoney(p.amount, p.currency)} · <span className="text-xs">{p.ref}</span>{p.is_simulated && <span className="ml-2 text-xs text-amber-700">SIMULATED</span>}</p>
          {p.confirmation && <p className="text-sm text-green-800 mb-3">Confirmed {fmtDate(p.confirmation.confirmed_at)} — basis: {p.confirmation.basis.replace(/_/g, " ")}{p.confirmation.remark ? ` — “${p.confirmation.remark}”` : ""}</p>}

          {p.method === "online" && (
            <>
              <h4 className="font-semibold mb-1">Gateway verification</h4>
              {p.verifications.length ? (
                <Table head={["Queried", "Gateway says", "Amount", "Signature", "Outcome", "Response hash"]}>
                  {p.verifications.map((v) => <tr key={v.id} className="border-b border-gray-100"><td className={td}>{fmtDate(v.status_query_at)}</td><td className={td}>{v.status_query_status}</td><td className={td}>{fmtMoney(v.gateway_amount, v.gateway_currency ?? "INR")}</td>
                    <td className={td}>{v.signature_valid === null ? "n/a" : v.signature_valid ? "valid" : "invalid"}</td><td className={td}><Badge status={v.outcome} /></td><td className={`${td} text-xs`}>{v.raw_response_sha256?.slice(0, 12) ?? "—"}…</td></tr>)}
                </Table>
              ) : <Empty>No verification recorded yet.</Empty>}
              <p className="text-xs text-gray-500 mb-3">Gateway transaction reference: {p.gateway_txn_ref ?? "—"}. A verified payment is not paid until you confirm it.</p>
              <div className="flex flex-wrap gap-2 mb-4">
                {p.status === "gateway_verified" && (<><div className="flex-1 min-w-[14rem]"><Field label="Remark (optional)"><input className={inputCls} value={remark} onChange={(e) => setRemark(e.target.value)} /></Field></div><Btn onClick={() => confirmOnline.mutate()} disabled={confirmOnline.isPending}>Confirm payment</Btn></>)}
                {["created", "initiated", "pending"].includes(p.status) && <Btn tone="secondary" onClick={() => reverify.mutate()} disabled={reverify.isPending}>Query gateway now</Btn>}
                {["created", "initiated", "pending"].includes(p.status) && (<><Btn tone="secondary" onClick={() => setDlg("close-expire")}>Expire payment</Btn><Btn tone="danger" onClick={() => setDlg("close-cancel")}>Cancel payment</Btn></>)}
                {p.status === "needs_review" && (<><Btn onClick={() => setDlg("resolve-reinstate")}>Reinstate</Btn><Btn tone="danger" onClick={() => setDlg("resolve-fail")}>Mark failed</Btn><Btn tone="secondary" onClick={() => setDlg("resolve-cancel")}>Mark cancelled</Btn></>)}
              </div>
            </>
          )}

          {p.method === "offline" && (
            <>
              <h4 className="font-semibold mb-1">Proof of payment (every version is kept)</h4>
              {p.evidence.length ? [...p.evidence].reverse().map((e) => (
                <div key={e.id} className="border border-gray-200 rounded-xl p-3 mb-3">
                  <div className="flex items-center justify-between gap-2 flex-wrap">
                    <div><b>Version {e.version}</b> <span className="text-xs text-gray-500">submitted {fmtDate(e.submitted_at)}</span>
                      {e.declared_reference && <div className="text-xs">Student&apos;s reference: {e.declared_reference}</div>}{e.student_note && <div className="text-xs">Note: {e.student_note}</div>}</div>
                    <Btn tone="secondary" onClick={() => downloadFile(api, `/sap/admin/files/${e.file.id}`, e.file.name)}>View / download PDF</Btn>
                  </div>
                  {e.review ? <div className="text-sm mt-2"><Badge status={e.review.decision} /> <span className="text-gray-500">{fmtDate(e.review.reviewed_at)}</span>{e.review.remark && <div>&ldquo;{e.review.remark}&rdquo;</div>}</div> : <p className="text-xs text-amber-700 mt-2">Awaiting your review.</p>}
                </div>
              )) : <Empty>No proof uploaded yet.</Empty>}
              {p.status === "awaiting_offline_review" && (
                <div className="border-t border-gray-200 pt-3">
                  <label className="flex items-start gap-2 text-sm mb-3"><input type="checkbox" className="mt-1" checked={attest} onChange={(e) => setAttest(e.target.checked)} /><span>I have verified this proof against the institution&apos;s payment records.</span></label>
                  <div className="flex flex-wrap gap-2">
                    <Btn onClick={() => review.mutate({ decision: "confirm" })} disabled={!attest || review.isPending}>Verify against records and confirm payment</Btn>
                    <Btn tone="secondary" onClick={() => setDlg("return")}>Return for correction</Btn>
                    <Btn tone="danger" onClick={() => setDlg("reject")}>Reject</Btn>
                  </div>
                </div>
              )}
            </>
          )}

          <h4 className="font-semibold mt-4 mb-1">Status history</h4>
          <Table head={["When", "From → To", "By", "Reason"]}>{p.history.map((h, i) => <tr key={i} className="border-b border-gray-100"><td className={td}>{fmtDate(h.at)}</td><td className={td}>{h.from ?? "—"} → {h.to}</td><td className={td}>{h.actor_type}</td><td className={td}>{h.reason ?? "—"}</td></tr>)}</Table>
          {p.events.length > 0 && (<><h4 className="font-semibold mt-4 mb-1">Gateway events</h4><Table head={["Received", "Source", "Kind", "Signature", "Outcome"]}>{p.events.map((e) => <tr key={e.id} className="border-b border-gray-100"><td className={td}>{fmtDate(e.received_at)}</td><td className={td}>{e.source}</td><td className={td}>{e.kind}</td><td className={td}>{e.signature_state}</td><td className={td}>{e.outcome ?? "—"}</td></tr>)}</Table></>)}
        </>
      )}
      {dlg === "return" && <RemarkDialog title="Return proof for correction" prompt="What must the student correct?" confirmLabel="Return to student" onClose={() => setDlg(null)} onSubmit={(t) => review.mutateAsync({ decision: "return", text: t })} />}
      {dlg === "reject" && <RemarkDialog title="Reject payment evidence" prompt="Reason for the final rejection" confirmLabel="Reject" onClose={() => setDlg(null)} onSubmit={(t) => review.mutateAsync({ decision: "reject", text: t })} />}
      {dlg === "close-expire" && <RemarkDialog title="Expire payment" prompt="Why is this payment being expired? (The gateway is checked first; a successful payment is never discarded.)" confirmLabel="Expire" onClose={() => setDlg(null)} onSubmit={(t) => close.mutateAsync({ action: "expire", text: t })} />}
      {dlg === "close-cancel" && <RemarkDialog title="Cancel payment" prompt="Why is this payment being cancelled?" confirmLabel="Cancel payment" onClose={() => setDlg(null)} onSubmit={(t) => close.mutateAsync({ action: "cancel", text: t })} />}
      {dlg === "resolve-reinstate" && <RemarkDialog title="Reinstate verified payment" prompt="Why is this payment valid?" confirmLabel="Reinstate" onClose={() => setDlg(null)} onSubmit={(t) => resolve.mutateAsync({ decision: "reinstate", text: t })} />}
      {dlg === "resolve-fail" && <RemarkDialog title="Mark payment failed" prompt="Remark" confirmLabel="Mark failed" onClose={() => setDlg(null)} onSubmit={(t) => resolve.mutateAsync({ decision: "fail", text: t })} />}
      {dlg === "resolve-cancel" && <RemarkDialog title="Mark payment cancelled" prompt="Remark" confirmLabel="Mark cancelled" onClose={() => setDlg(null)} onSubmit={(t) => resolve.mutateAsync({ decision: "cancel", text: t })} />}
    </Modal>
  );
}
