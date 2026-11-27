"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { ageOf, ATTEMPT_OUTCOME_LABEL, FINDING_KIND_LABEL, fmtDate, fmtMoney, PAYMENT_STATUS_LABEL, REVIEW_REASON_LABEL, uuidOrNull } from "@/lib/sap/format";
import { Badge, Btn, Card, downloadFile, Empty, errToast, Field, inputCls, Modal, RemarkDialog, Table, td } from "@/components/sap/ui";

// SAP Administrator — payments. ONLINE: the server verifies authoritatively (gateway_verified); only THIS page's "Confirm payment"
// confirms it. OFFLINE: "Verify against records and confirm" is ONE action; returning proof needs a remark and is not a failed payment.
const { api } = SAP_PORTALS.admin;

interface Row { id: string; ref: string; method: string; status: string; amount: string; currency: string; gateway: string | null; is_simulated: boolean; student: { name: string; roll: string | null } | null; created_at: string; expires_at?: string | null; review_reason?: string | null; is_duplicate?: boolean; obligation_status?: string | null }
interface Overview {
  by_status: Record<string, { count: number; oldest_at: string | null }>; in_flight_past_expiry: number; review_reasons: Record<string, number>; open_findings: Record<string, number>;
  gateway_trouble_24h: Record<string, number>; gateway_configured: string | null;
  reconciliation: { configured: boolean; lookback_days: number | null; last_run: { status: string; source: string; started_at: string; finished_at: string | null; gateway_health: string | null; counts: Record<string, unknown> | null; error: string | null } | null };
  worker: { health: string; cycle_status?: string | null; last_counts?: { degraded_reasons?: string[] } | null; last_run_at: string | null; last_success_at: string | null; last_error_at: string | null; last_error: string | null; run_count: number; error_count: number; poll_interval_seconds: number | null };
}
interface Finding { id: string; kind: string; payment_id: string; ref: string | null; payment_status: string | null; amount: string | null; first_seen_at: string; last_seen_at: string }
interface Detail extends Row {
  gateway_attempts: { kind: string; outcome: string; error_class: string | null; tries: number; duration_ms: number; source: string; at: string }[];
  related_payments: { id: string; ref: string; method: string; status: string; amount: string; created_at: string; confirmed_at: string | null; review_reason: string | null; this: boolean }[];
  review_notes: { action: string; at: string; remark: string | null }[];
  open_findings: { kind: string; first_seen_at: string }[];
  gateway_txn_ref: string | null; verified_at: string | null; confirmed_at: string | null;
  history: { from: string | null; to: string; actor_type: string; reason: string | null; at: string }[];
  events: { id: string; source: string; kind: string; signature_state: string; outcome: string | null; raw_body_sha256: string | null; received_at: string }[];
  verifications: { id: string; signature_valid: boolean | null; status_query_status: string; status_query_at: string; gateway_txn_ref: string | null; gateway_amount: string | null; gateway_currency: string | null; raw_response_sha256: string | null; outcome: string }[];
  evidence: { id: string; version: number; declared_reference: string | null; student_note: string | null; submitted_at: string; file: { id: string; name: string; sha256: string }; review: { decision: string; remark: string | null; reviewed_at: string; verified_against_records: boolean } | null }[];
  confirmation: { confirmed_by: string; confirmed_at: string; basis: string; remark: string | null } | null;
  refunds?: { id: string; status: string; amount: string; currency: string; reason: string; eligible_remark: string | null }[];
  finance_requests?: { id: string; kind: string; status: string; requested_at: string; decision_remark: string | null }[];
  admission?: { id: string; status: string } | null;
}

const QUEUES = [
  ["overview", "Overview"], ["findings", "Reconciliation findings"],
  ["gateway_verified", "Online — awaiting confirmation"], ["awaiting_offline_review", "Offline — evidence to review"], ["needs_review", "Held for review"],
  ["confirmed", "Confirmed"], ["", "All payments"],
] as const;

export default function PaymentsPage() {
  const [queue, setQueue] = useState<string>("overview");
  const [open, setOpen] = useState<string | null>(() => (typeof window === "undefined" ? null : uuidOrNull(new URLSearchParams(window.location.search).get("open"))));       // deep link: /sap/admin/payments?open=<payment id> (only a well-formed UUID is used)
  const isList = queue !== "overview" && queue !== "findings";
  const list = useQuery<{ total: number; items: Row[] }>({ queryKey: ["sap", "admin", "payments", queue], enabled: isList, queryFn: async () => (await api.get("/sap/admin/payments", { params: { status: queue || undefined, limit: 100 } })).data });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Payments</h1>
      <div className="flex flex-wrap gap-2 mb-4">{QUEUES.map(([v, l]) => <Btn key={v} tone={queue === v ? "primary" : "secondary"} onClick={() => setQueue(v)}>{l}</Btn>)}</div>
      {queue === "overview" && <OverviewPanel onPick={setQueue} />}
      {queue === "findings" && <FindingsPanel onOpen={setOpen} />}
      {isList && <Card title={QUEUES.find(([v]) => v === queue)?.[1]}>
        {list.data?.items.length ? (
          <Table head={["Student", "Method", "Amount", "Status", "Reference", "Created", ""]}>
            {list.data.items.map((p) => (
              <tr key={p.id} className="border-b border-gray-100">
                <td className={td}>{p.student?.name}<div className="text-xs text-gray-500">{p.student?.roll}</div></td><td className={td}>{p.method}{p.is_simulated ? <span className="ml-1 text-xs text-amber-700">(simulated)</span> : null}</td>
                <td className={td}>{fmtMoney(p.amount, p.currency)}</td><td className={td}><Badge status={p.status} map={PAYMENT_STATUS_LABEL} />{p.status === "needs_review" && <div className="text-xs text-amber-800 mt-1">{p.is_duplicate ? "DUPLICATE — " : ""}{REVIEW_REASON_LABEL[p.review_reason ?? "unspecified"] ?? p.review_reason}</div>}</td><td className={`${td} text-xs`}>{p.ref}</td><td className={td}>{fmtDate(p.created_at)}<div className="text-xs text-gray-500">age {ageOf(p.created_at)}</div>{p.expires_at && ["created", "initiated", "pending"].includes(p.status) ? <div className="text-xs text-gray-500">expires {fmtDate(p.expires_at)}</div> : null}</td>
                <td className={td}><Btn onClick={() => setOpen(p.id)}>Open</Btn></td>
              </tr>
            ))}
          </Table>
        ) : <Empty>{list.isLoading ? "Loading…" : "Nothing in this queue."}</Empty>}
      </Card>}
      {open && <PaymentModal id={open} onClose={() => setOpen(null)} />}
    </div>
  );
}

function PaymentModal({ id, onClose }: { id: string; onClose: () => void }) {
  const qc = useQueryClient();
  const [dlg, setDlg] = useState<"return" | "reject" | "resolve-fail" | "resolve-cancel" | "resolve-reinstate" | "resolve-note" | "close-expire" | "close-cancel" | "request-expiry" | "request-cancel" | "refund-eligible" | "refund-ineligible" | null>(null);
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
  const closeKinds = ["expiry_confirmation", "cancellation_confirmation"];
  const approvedClose = d.data?.finance_requests?.find((r) => closeKinds.includes(r.kind) && r.status === "approved");
  const pendingClose = d.data?.finance_requests?.find((r) => closeKinds.includes(r.kind) && r.status === "pending");
  const close = useMutation({ mutationFn: async ({ action, text }: { action: "expire" | "cancel"; text: string }) => (await api.post(`/sap/admin/payments/${id}/close`, { action, remark: text, finance_request_id: approvedClose?.id })).data, onSuccess: () => { toast.success("Payment closed."); refresh(); }, onError: (e) => errToast(e, "Could not close the payment.") });
  const requestClose = useMutation({ mutationFn: async ({ kind, text }: { kind: string; text: string }) => (await api.post("/sap/admin/finance-requests", { kind, payment_id: id, remark: text })).data, onSuccess: () => { toast.success("Sent to Finance & Accounts."); refresh(); }, onError: (e) => errToast(e, "Could not raise the request.") });
  const refundDecision = useMutation({ mutationFn: async ({ decision, text }: { decision: "eligible" | "ineligible"; text: string }) => (await api.post(`/sap/admin/payments/${id}/refund-decision`, { decision, remark: text })).data, onSuccess: (_r, v) => { toast.success(v.decision === "eligible" ? "Refund handed to Finance & Accounts." : "Recorded."); refresh(); }, onError: (e) => errToast(e, "Could not record the decision.") });
  const withdrawRefund = useMutation({ mutationFn: async ({ rid, text }: { rid: string; text: string }) => (await api.post(`/sap/admin/refunds/${rid}/withdraw`, { remark: text })).data, onSuccess: () => { toast.success("Refund withdrawn."); refresh(); }, onError: (e) => errToast(e, "Could not withdraw the refund.") });
  const resolve = useMutation({ mutationFn: async ({ decision, text }: { decision: string; text: string }) => (await api.post(`/sap/admin/payments/${id}/resolve-review`, { decision, remark: text })).data, onSuccess: () => { toast.success("Resolved."); refresh(); }, onError: (e) => errToast(e, "Could not resolve.") });
  const p = d.data;
  return (
    <Modal title={p ? `${p.method === "online" ? "Online" : "Offline"} payment — ${p.student?.name}` : "Payment"} onClose={onClose} wide>
      {p && (
        <>
          <p className="text-sm mb-3"><Badge status={p.status} map={PAYMENT_STATUS_LABEL} /> · {fmtMoney(p.amount, p.currency)} · <span className="text-xs">{p.ref}</span>{p.is_simulated && <span className="ml-2 text-xs text-amber-700">SIMULATED</span>}</p>
          {p.confirmation && <p className="text-sm text-green-800 mb-3">Confirmed {fmtDate(p.confirmation.confirmed_at)} — basis: {p.confirmation.basis.replace(/_/g, " ")}{p.confirmation.remark ? ` — “${p.confirmation.remark}”` : ""}</p>}

          {p.refunds && p.refunds.length > 0 && (<div className="mb-3 text-sm"><h4 className="font-semibold mb-1">Refunds</h4><ul className="list-disc pl-5">{p.refunds.map((r) => <li key={r.id}>{fmtMoney(r.amount, r.currency)} <Badge status={r.status} /> — {r.eligible_remark}{r.status === "eligible" && <> <Btn tone="secondary" onClick={() => withdrawRefund.mutate({ rid: r.id, text: "Eligibility withdrawn by the SAP Administrator" })}>Withdraw</Btn></>}</li>)}</ul></div>)}
          {p.finance_requests && p.finance_requests.length > 0 && (<div className="mb-3 text-sm"><h4 className="font-semibold mb-1">Finance &amp; Accounts requests</h4><ul className="list-disc pl-5">{p.finance_requests.map((r) => <li key={r.id}>{r.kind.replace(/_/g, " ")} <Badge status={r.status} /> {fmtDate(r.requested_at)}{r.decision_remark ? ` — “${r.decision_remark}”` : ""}</li>)}</ul></div>)}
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
                {["created", "initiated", "pending"].includes(p.status) && (<>
                  {approvedClose ? (approvedClose.kind === "expiry_confirmation"
                    ? <Btn tone="secondary" onClick={() => setDlg("close-expire")}>Expire payment (Finance confirmed)</Btn>
                    : <Btn tone="danger" onClick={() => setDlg("close-cancel")}>Cancel payment (Finance confirmed)</Btn>)
                    : pendingClose ? <span className="text-sm text-amber-800 self-center">Waiting for Finance &amp; Accounts to confirm the {pendingClose.kind === "expiry_confirmation" ? "expiry" : "cancellation"}…</span>
                    : <><Btn tone="secondary" onClick={() => setDlg("request-expiry")} title="Expiring an unresolved online payment needs Finance & Accounts' confirmation">Ask Finance to confirm expiry</Btn>
                        <Btn tone="danger" onClick={() => setDlg("request-cancel")} title="Cancelling an unresolved online payment needs Finance & Accounts' confirmation">Ask Finance to confirm cancellation</Btn></>}
                  </>)}
                {p.status === "confirmed" && p.admission?.status === "rejected" && !p.refunds?.some((r) => ["eligible", "submitting", "unknown", "succeeded"].includes(r.status)) && (<><Btn onClick={() => setDlg("refund-eligible")} title="The admission is rejected: this payment may be refunded in full">Refund in full…</Btn><Btn tone="secondary" onClick={() => setDlg("refund-ineligible")}>Not refundable…</Btn></>)}
                {p.status === "needs_review" && !p.is_duplicate && (<><Btn onClick={() => setDlg("resolve-reinstate")}>Reinstate</Btn><Btn tone="danger" onClick={() => setDlg("resolve-fail")}>Mark failed</Btn><Btn tone="secondary" onClick={() => setDlg("resolve-cancel")}>Mark cancelled</Btn></>)}
                {p.status === "needs_review" && <Btn tone="secondary" onClick={() => setDlg("resolve-note")}>Add review note</Btn>}
              </div>
              {p.status === "needs_review" && (
                <div className={`rounded-xl border p-3 mb-4 text-sm ${p.is_duplicate ? "border-red-300 bg-red-50" : "border-amber-300 bg-amber-50"}`}>
                  <b>{REVIEW_REASON_LABEL[p.review_reason ?? "unspecified"] ?? p.review_reason}</b>
                  {p.is_duplicate ? <p className="mt-1">Money was received for a fee that is <b>already paid</b>. It is not credited and not refunded automatically. It stays in manual review until AVFU&apos;s refund / reversal policy is in place, so it cannot be reinstated, failed or cancelled — add review notes only.</p>
                    : <p className="mt-1">Nothing has been credited. Reinstating only makes the payment confirmable; it still needs your separate confirmation.</p>}
                </div>
              )}
              {p.related_payments.length > 1 && (<><h4 className="font-semibold mb-1">All payments for this fee</h4>
                <Table head={["Reference", "Method", "Status", "Amount", "Created", ""]}>{p.related_payments.map((r) => <tr key={r.id} className="border-b border-gray-100"><td className={`${td} text-xs`}>{r.ref}</td><td className={td}>{r.method}</td><td className={td}><Badge status={r.status} map={PAYMENT_STATUS_LABEL} /></td><td className={td}>{fmtMoney(r.amount, p.currency)}</td><td className={td}>{fmtDate(r.created_at)}</td><td className={td}>{r.this ? "this payment" : ""}</td></tr>)}</Table></>)}
              {p.review_notes.length > 0 && (<><h4 className="font-semibold mt-3 mb-1">Review notes</h4><ul className="text-sm mb-3 list-disc pl-5">{p.review_notes.map((n, i) => <li key={i}>{fmtDate(n.at)} — {n.remark}</li>)}</ul></>)}
              <h4 className="font-semibold mb-1">Gateway calls <span className="text-xs font-normal text-gray-500">(an unreachable gateway is not a failed payment)</span></h4>
              {p.gateway_attempts.length ? (
                <Table head={["When", "Call", "Result", "Tries", "Took", "By"]}>{p.gateway_attempts.map((a, i) => <tr key={i} className="border-b border-gray-100"><td className={td}>{fmtDate(a.at)}</td><td className={td}>{a.kind.replace("_", " ")}</td><td className={td}><Badge status={a.outcome === "ok" ? "confirmed" : a.outcome === "unknown_status" ? "needs_review" : "failed"} map={{ confirmed: ATTEMPT_OUTCOME_LABEL[a.outcome] ?? a.outcome, needs_review: ATTEMPT_OUTCOME_LABEL[a.outcome] ?? a.outcome, failed: ATTEMPT_OUTCOME_LABEL[a.outcome] ?? a.outcome }} /></td><td className={td}>{a.tries}</td><td className={td}>{a.duration_ms} ms</td><td className={td}>{a.source}</td></tr>)}</Table>
              ) : <Empty>No gateway calls recorded.</Empty>}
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
      {dlg === "request-expiry" && <RemarkDialog title="Ask Finance & Accounts to confirm expiry" prompt="Why should this unresolved payment be treated as expired? (The gateway has not said it is closed.)" confirmLabel="Send to Finance" onClose={() => setDlg(null)} onSubmit={(t) => requestClose.mutateAsync({ kind: "expiry_confirmation", text: t })} />}
      {dlg === "request-cancel" && <RemarkDialog title="Ask Finance & Accounts to confirm cancellation" prompt="Why should this unresolved payment be cancelled? (The gateway has not said it is closed.)" confirmLabel="Send to Finance" onClose={() => setDlg(null)} onSubmit={(t) => requestClose.mutateAsync({ kind: "cancellation_confirmation", text: t })} />}
      {dlg === "refund-eligible" && <RemarkDialog title="Refund this payment in full" prompt="Why is this payment refundable? (Finance & Accounts initiates the refund; the full amount is always refunded.)" confirmLabel="Hand to Finance" onClose={() => setDlg(null)} onSubmit={(t) => refundDecision.mutateAsync({ decision: "eligible", text: t })} />}
      {dlg === "refund-ineligible" && <RemarkDialog title="Not refundable" prompt="Why is this payment not refundable? (Recorded; nothing changes.)" confirmLabel="Record" onClose={() => setDlg(null)} onSubmit={(t) => refundDecision.mutateAsync({ decision: "ineligible", text: t })} />}
      {dlg === "close-expire" && <RemarkDialog title="Expire payment" prompt="Why is this payment being expired? (The gateway is checked first; a successful payment is never discarded.)" confirmLabel="Expire" onClose={() => setDlg(null)} onSubmit={(t) => close.mutateAsync({ action: "expire", text: t })} />}
      {dlg === "close-cancel" && <RemarkDialog title="Cancel payment" prompt="Why is this payment being cancelled?" confirmLabel="Cancel payment" onClose={() => setDlg(null)} onSubmit={(t) => close.mutateAsync({ action: "cancel", text: t })} />}
      {dlg === "resolve-reinstate" && <RemarkDialog title="Reinstate verified payment" prompt="Why is this payment valid?" confirmLabel="Reinstate" onClose={() => setDlg(null)} onSubmit={(t) => resolve.mutateAsync({ decision: "reinstate", text: t })} />}
      {dlg === "resolve-note" && <RemarkDialog title="Add review note" prompt="Note (kept in the audit trail; the payment stays in review)" confirmLabel="Save note" onClose={() => setDlg(null)} onSubmit={(t) => resolve.mutateAsync({ decision: "note", text: t })} />}
      {dlg === "resolve-fail" && <RemarkDialog title="Mark payment failed" prompt="Remark" confirmLabel="Mark failed" onClose={() => setDlg(null)} onSubmit={(t) => resolve.mutateAsync({ decision: "fail", text: t })} />}
      {dlg === "resolve-cancel" && <RemarkDialog title="Mark payment cancelled" prompt="Remark" confirmLabel="Mark cancelled" onClose={() => setDlg(null)} onSubmit={(t) => resolve.mutateAsync({ decision: "cancel", text: t })} />}
    </Modal>
  );
}

function OverviewPanel({ onPick }: { onPick: (q: string) => void }) {
  const qc = useQueryClient();
  const o = useQuery<Overview>({ queryKey: ["sap", "admin", "payments-overview"], refetchInterval: 30000, queryFn: async () => (await api.get("/sap/admin/payments-overview")).data });
  const run = useMutation({
    mutationFn: async () => (await api.post("/sap/admin/reconciliation/run")).data as { status: string; gateway_health: string | null },
    onSuccess: (r) => { toast[r.status === "completed" ? "success" : "message"](r.status === "already_running" ? "A reconciliation pass is already running." : r.status === "completed" ? `Reconciliation finished (gateway: ${r.gateway_health ?? "n/a"}).` : "Reconciliation did not complete."); qc.invalidateQueries({ queryKey: ["sap", "admin"] }); },
    onError: (e) => errToast(e, "Could not run reconciliation."),
  });
  const d = o.data;
  if (!d) return <Empty>{o.isLoading ? "Loading…" : "Overview unavailable."}</Empty>;
  const interesting = ["gateway_verified", "awaiting_offline_review", "needs_review", "initiated", "pending", "expired", "failed", "confirmed"];
  const w = d.worker, last = d.reconciliation.last_run;
  return (
    <div className="space-y-4">
      <Card title="Payments by status">
        <Table head={["Status", "Count", "Oldest", ""]}>
          {interesting.map((s) => <tr key={s} className="border-b border-gray-100"><td className={td}><Badge status={s} map={PAYMENT_STATUS_LABEL} /></td><td className={td}>{d.by_status[s]?.count ?? 0}</td><td className={td}>{d.by_status[s]?.count ? `${fmtDate(d.by_status[s].oldest_at)} (${ageOf(d.by_status[s].oldest_at)})` : "—"}</td>
            <td className={td}>{["gateway_verified", "awaiting_offline_review", "needs_review", "confirmed"].includes(s) && d.by_status[s]?.count ? <Btn tone="secondary" onClick={() => onPick(s)}>Open queue</Btn> : null}</td></tr>)}
        </Table>
        {d.in_flight_past_expiry > 0 && <p className="text-sm text-red-700 mt-2">{d.in_flight_past_expiry} online payment(s) are past their expiry and still in flight — the expiry worker has not processed them (see worker health).</p>}
        {Object.keys(d.review_reasons).length > 0 && <p className="text-sm mt-2">Held for review: {Object.entries(d.review_reasons).map(([k, n]) => `${REVIEW_REASON_LABEL[k] ?? k} (${n})`).join(" · ")}</p>}
      </Card>
      <Card title="Expiry worker">
        <p className="text-sm"><Badge status={w.health} map={{ running: "Running", degraded: "Running, but the last cycle was not fully healthy", stale: "Not reporting — check the worker process", never_run: "Never reported" }} /> {w.last_run_at ? `last cycle ${fmtDate(w.last_run_at)} (${ageOf(w.last_run_at)} ago)` : ""}</p>
        {w.health === "degraded" && <p className="text-sm text-amber-800 mt-1">The worker is running but the last cycle hit problems{w.last_counts?.degraded_reasons?.length ? `: ${w.last_counts.degraded_reasons.join(", ")}` : ""}. Gateway outages are not failed payments; payments are left unchanged and retried.</p>}
        <p className="text-xs text-gray-500">Cycles: {w.run_count} · last fully healthy cycle: {w.last_success_at ? fmtDate(w.last_success_at) : "none yet"} · errors: {w.error_count}{w.last_error ? ` · last error: ${w.last_error} at ${fmtDate(w.last_error_at)}` : ""}{w.poll_interval_seconds ? ` · every ${w.poll_interval_seconds}s` : ""}. Expiry is also enforced on demand if the worker is down.</p>
      </Card>
      <Card title="Reconciliation">
        {!d.reconciliation.configured && <p className="text-sm text-amber-700 mb-2">Not configured: SAP_PAYMENT_RECONCILIATION_DAYS has not been set on the server.</p>}
        {last ? <p className="text-sm">Last pass: <Badge status={last.status} /> {fmtDate(last.started_at)} ({last.source}) · gateway: {last.gateway_health ? <Badge status={last.gateway_health} map={{ ok: "reachable", degraded: "partly unreachable", unavailable: "unreachable", not_checked: "not checked" }} /> : "—"} · look-back {d.reconciliation.lookback_days} days{last.error ? ` · error: ${last.error}` : ""}</p> : <p className="text-sm text-gray-500">No pass has run yet.</p>}
        <p className="text-xs text-gray-500 mb-2">Reconciliation re-checks closed online payments with the gateway and lists what needs a person. It never credits, refunds, reverses or confirms anything.</p>
        <div className="flex flex-wrap gap-2 items-center"><Btn onClick={() => run.mutate()} disabled={run.isPending || !d.reconciliation.configured}>Run reconciliation now</Btn><Btn tone="secondary" onClick={() => onPick("findings")}>View findings ({Object.values(d.open_findings).reduce((a, b) => a + b, 0)})</Btn></div>
        {Object.keys(d.gateway_trouble_24h).length > 0 && <p className="text-sm text-red-700 mt-2">Gateway trouble in the last 24 h: {Object.entries(d.gateway_trouble_24h).map(([k, n]) => `${ATTEMPT_OUTCOME_LABEL[k] ?? k} ×${n}`).join(", ")}. These are connection problems, not failed payments.</p>}
      </Card>
    </div>
  );
}

function FindingsPanel({ onOpen }: { onOpen: (id: string) => void }) {
  const f = useQuery<{ total: number; items: Finding[] }>({ queryKey: ["sap", "admin", "findings"], queryFn: async () => (await api.get("/sap/admin/reconciliation/findings", { params: { limit: 200 } })).data });
  return (
    <Card title="Open reconciliation findings">
      {f.data?.items.length ? (
        <Table head={["Finding", "Payment", "Status", "Amount", "First seen", ""]}>
          {f.data.items.map((x) => <tr key={x.id} className="border-b border-gray-100"><td className={td}>{FINDING_KIND_LABEL[x.kind] ?? x.kind}</td><td className={`${td} text-xs`}>{x.ref}</td><td className={td}>{x.payment_status ? <Badge status={x.payment_status} map={PAYMENT_STATUS_LABEL} /> : "—"}</td><td className={td}>{x.amount ? fmtMoney(x.amount) : "—"}</td><td className={td}>{fmtDate(x.first_seen_at)} ({ageOf(x.first_seen_at)})</td><td className={td}><Btn onClick={() => onOpen(x.payment_id)}>Open</Btn></td></tr>)}
        </Table>
      ) : <Empty>{f.isLoading ? "Loading…" : "No open findings."}</Empty>}
    </Card>
  );
}
