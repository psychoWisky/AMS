"use client";
import { CheckoutLaunchError, launchAce, launchCheckout, type CheckoutInstruction } from "@/lib/sap/checkout";
import { useRef, useState } from "react";
import { useParams, useRouter } from "next/navigation";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { ADMISSION_STATUS_LABEL, CLEARANCE_STATUS_LABEL, fmtDate, fmtMoney, newIdempotencyKey, PAYMENT_STATUS_LABEL } from "@/lib/sap/format";
import { Badge, Btn, Card, downloadFile, Empty, errToast, Field, inputCls, Modal, Table, td } from "@/components/sap/ui";

// SAP Student — one admission: clearance form (download template, upload, history, correction remarks), the fee, and payment (online or
// offline). Nothing on this page decides anything: clearance, payment and admission statuses are read from the server, and a payment is
// only ever "paid" after an administrator confirms it.
// The client defaults to JSON; multipart must be declared so axios sends the FormData (boundary added automatically).
const MULTIPART = { headers: { "Content-Type": "multipart/form-data" } };
const { api } = SAP_PORTALS.student;

interface Pay {
  message?: string; can_retry?: boolean; under_review?: boolean; refund?: { status: string; completed_at: string | null } | null;
  id: string; ref: string; method: string; status: string; display_status: string; amount: string; currency: string; is_simulated: boolean; created_at: string; expires_at: string | null; can_cancel: boolean; latest_remark: string | null;
  evidence: { version: number; declared_reference: string | null; submitted_at: string; file: { id: string; name: string }; review: { decision: string; remark: string | null } | null }[];
}
interface Adm {
  id: string; status: string; decision_remark: string | null;
  window: { name: string } | null; target_term: string | null;
  clearance: { case_id: string | null; status: string | null; approved: boolean; latest_remark: string | null; can_upload: boolean; template: { version: number } | null;
    history: { version: number; submitted_at: string; file: { id: string; name: string }; reviews: { decision: string; remark: string | null; reviewed_at: string }[] }[] };
  obligation: { id: string; total: string; currency: string; status: string; payable: boolean; lines: { code: string; name: string; amount: string }[] } | null;
  payments: Pay[];
  previous_obligations?: { obligation_id: string; total: string; currency: string; paid_at: string | null; payments: Pay[] }[];
  new_payment_required?: boolean;
}

export default function AdmissionDetail() {
  const { id } = useParams<{ id: string }>();
  const router = useRouter();
  const qc = useQueryClient();
  const q = useQuery<Adm>({ queryKey: ["sap", "student", "admission", id], queryFn: async () => (await api.get(`/sap/student/admissions/${id}`)).data, refetchInterval: (query) => (query.state.data?.payments.some((p) => ["created", "initiated", "pending"].includes(p.status)) ? 5000 : 15000) });
  const instr = useQuery<{ instructions: string | null }>({ queryKey: ["sap", "student", "instructions"], queryFn: async () => (await api.get("/sap/student/offline-instructions")).data });
  const refresh = () => qc.invalidateQueries({ queryKey: ["sap", "student"] });
  // One idempotency key per payment INTENT: a retried click re-sends the same key and gets the same payment back.
  const onlineKey = useRef(newIdempotencyKey());
  const offlineKey = useRef(newIdempotencyKey());
  const [clrNote, setClrNote] = useState("");
  const [cancelId, setCancelId] = useState<string | null>(null);      // the payment the student is being asked to confirm cancelling
  const clrFile = useRef<HTMLInputElement>(null);

  const upload = useMutation({
    mutationFn: async (file: File) => { const fd = new FormData(); fd.append("file", file); if (clrNote) fd.append("note", clrNote); return (await api.post(`/sap/student/admissions/${id}/clearance`, fd, MULTIPART)).data; },
    onSuccess: () => { toast.success("Clearance form submitted for review."); setClrNote(""); if (clrFile.current) clrFile.current.value = ""; refresh(); }, onError: (e) => errToast(e, "Upload failed."),
  });
  const payOnline = useMutation({
    mutationFn: async () => (await api.post(`/sap/student/obligations/${q.data!.obligation!.id}/payments/online`, null, { headers: { "Idempotency-Key": onlineKey.current } })).data as { ref: string; checkout: CheckoutInstruction | null },
    onSuccess: (r) => {
      onlineKey.current = newIdempotencyKey();
      if (r.checkout?.kind === "simulator") router.push(`/sap/payments/simulator?ref=${encodeURIComponent(r.ref)}`);
      else if (r.checkout?.kind === "billdesk_ace") {
        // The SDK opens on THIS page (the parent keeps polling the payment below); the status page is only for a launch that never started.
        refresh();
        launchAce(r.checkout).catch((e) => toast.error(e instanceof CheckoutLaunchError ? `${e.message} Your payment has not failed, but the one-time payment link is lost: cancel this payment below and start again, or check its status.` : "Could not open the payment window."));
      } else if (r.checkout?.url) launchCheckout(r.checkout);
      else router.push(`/sap/payments/return?ref=${encodeURIComponent(r.ref)}`);
    },
    onError: (e) => errToast(e, "Could not start the online payment."),
  });
  const payOffline = useMutation({
    mutationFn: async () => (await api.post(`/sap/student/obligations/${q.data!.obligation!.id}/payments/offline`, null, { headers: { "Idempotency-Key": offlineKey.current } })).data,
    onSuccess: () => { offlineKey.current = newIdempotencyKey(); toast.success("Offline payment recorded. Pay using the instructions below, then upload your proof."); refresh(); }, onError: (e) => errToast(e, "Could not record the offline payment."),
  });
  const cancel = useMutation({ mutationFn: async (pid: string) => (await api.post(`/sap/student/payments/${pid}/cancel`)).data, onSuccess: () => { toast.success("Cancelled."); setCancelId(null); refresh(); }, onError: (e) => { setCancelId(null); errToast(e, "Could not cancel."); } });

  const a = q.data;
  if (!a) return <p className="text-gray-600">{q.isError ? "This admission could not be loaded." : "Loading…"}</p>;
  const cl = a.clearance;
  return (
    <div className="max-w-3xl mx-auto">
      <h1 className="text-2xl font-bold mb-1">{a.window?.name}</h1>
      <p className="text-gray-700 mb-4">Admission to {a.target_term} · <Badge status={a.status} map={ADMISSION_STATUS_LABEL} /></p>
      {a.decision_remark && <div className="bg-amber-50 border border-amber-200 rounded-xl p-3 text-sm mb-4">Administrator&apos;s remark: {a.decision_remark}</div>}
      {a.status === "completed" && <div className="bg-green-50 border border-green-200 rounded-xl p-3 text-sm mb-4">Your semester admission has been confirmed.</div>}
      {a.new_payment_required && !["rejected", "cancelled", "completed"].includes(a.status) && (            // not after a later rejection / cancellation / completion
        <div role="status" className="bg-blue-50 border border-blue-200 rounded-xl p-4 text-sm mb-4" data-testid="new-payment-required">
          <p className="font-semibold mb-1">Your admission has been reopened — a new payment is required.</p>
          <p>Your earlier payment was refunded in full, so it no longer counts towards this admission. To continue, please pay the new fee shown below in step 3. Your earlier payment and its refund stay on record (see &ldquo;Earlier payment (refunded)&rdquo;).</p>
        </div>
      )}
      {a.previous_obligations && a.previous_obligations.length > 0 && (
        <Card title="Earlier payment (refunded)">
          <p className="text-sm text-gray-600 mb-3">These payments were refunded. They are kept for your records and are <b>not</b> counted for the current fee.</p>
          {a.previous_obligations.map((o, i) => (
            <div key={o.obligation_id} className="border border-gray-200 rounded-xl p-3 mb-2" data-testid="previous-cycle">
              <p className="mb-1">Fee {a.previous_obligations!.length > 1 ? `#${i + 1} ` : ""}<b>{fmtMoney(o.total, o.currency)}</b>{o.paid_at ? ` · paid ${fmtDate(o.paid_at)}` : ""} <span className="inline-block text-xs font-semibold px-2 py-0.5 rounded-full bg-gray-100 text-gray-700">Refunded</span></p>
              {o.payments.map((p) => (
                <p key={p.id} className="text-sm text-gray-700">{p.method === "online" ? "Online" : "Offline"} payment {p.ref} — {fmtMoney(p.amount, p.currency)}{" "}
                  {p.refund?.status === "refunded" ? `(refunded${p.refund.completed_at ? ` ${fmtDate(p.refund.completed_at)}` : ""})` : ""}</p>
              ))}
            </div>
          ))}
        </Card>
      )}

      <Card title="1. Clearance form">
        <p className="mb-3"><Badge status={cl.status} map={CLEARANCE_STATUS_LABEL} /></p>
        {cl.latest_remark && <div className="bg-amber-50 border border-amber-200 rounded-xl p-3 text-sm mb-3"><b>Correction requested:</b> {cl.latest_remark}</div>}
        <div className="mb-3">{cl.template ? <Btn tone="secondary" onClick={() => downloadFile(api, `/sap/student/admissions/${id}/clearance-template`, "AVFU-clearance-form.pdf")}>Download the prescribed clearance form</Btn> : <span className="text-sm text-gray-500">The prescribed clearance form has not been published yet.</span>}</div>
        {cl.can_upload && (
          <div className="border border-gray-200 rounded-xl p-3 mb-3">
            <Field label={cl.status === "returned_for_correction" ? "Upload the corrected form (PDF)" : "Upload your completed form (PDF)"}><input ref={clrFile} type="file" accept="application/pdf,.pdf" className={inputCls} /></Field>
            <Field label="Note (optional)"><input className={inputCls} value={clrNote} onChange={(e) => setClrNote(e.target.value)} /></Field>
            <Btn onClick={() => { const f = clrFile.current?.files?.[0]; if (f) upload.mutate(f); else toast.error("Choose a PDF file first."); }} disabled={upload.isPending}>Submit for review</Btn>
          </div>
        )}
        {cl.status === "approved" && <p className="text-sm text-gray-600 mb-3">Your clearance is approved. If it needs correction, the administrator will reopen it.</p>}
        {cl.history.length > 0 && (
          <Table head={["Version", "Submitted", "File", "Review"]}>
            {[...cl.history].reverse().map((h) => (
              <tr key={h.version} className="border-b border-gray-100"><td className={td}>v{h.version}</td><td className={td}>{fmtDate(h.submitted_at)}</td>
                <td className={td}><button className="text-[#0D6E6E] underline" onClick={() => downloadFile(api, `/sap/student/files/${h.file.id}`, h.file.name)}>{h.file.name}</button></td>
                <td className={td}>{h.reviews.length ? h.reviews.map((r, i) => <div key={i}><Badge status={r.decision} />{r.remark ? <span className="text-xs text-gray-600"> {r.remark}</span> : null}</div>) : <span className="text-xs text-gray-500">Awaiting review</span>}</td></tr>
            ))}
          </Table>
        )}
      </Card>

      <Card title="2. Semester fee">
        {a.obligation ? (
          <>
            <Table head={["Component", "Amount"]}>{a.obligation.lines.map((l) => <tr key={l.code} className="border-b border-gray-100"><td className={td}>{l.name}</td><td className={td}>{fmtMoney(l.amount, a.obligation!.currency)}</td></tr>)}</Table>
            <p className="mt-3 text-lg"><b>Amount due (full payment): {fmtMoney(a.obligation.total, a.obligation.currency)}</b> <Badge status={a.obligation.status} /></p>
            <p className="text-xs text-gray-500">The fee is fixed when your clearance is approved. Only full payment is accepted.</p>
          </>
        ) : <Empty>The fee is shown here once your clearance form is approved.</Empty>}
      </Card>

      {a.obligation && (
        <Card title="3. Payment">
          {a.obligation.payable && (
            <div className="grid md:grid-cols-2 gap-4 mb-4">
              <div className="border border-gray-200 rounded-xl p-3"><h4 className="font-semibold mb-1">Pay online</h4><p className="text-sm text-gray-600 mb-2">You are taken to the payment gateway. Your payment counts only after the university verifies and confirms it.</p><Btn onClick={() => payOnline.mutate()} disabled={payOnline.isPending}>Pay {fmtMoney(a.obligation.total, a.obligation.currency)} online</Btn></div>
              <div className="border border-gray-200 rounded-xl p-3"><h4 className="font-semibold mb-1">Pay offline</h4><p className="text-sm text-gray-600 mb-2">Pay using an approved offline method, then upload your receipt. A receipt alone is not proof of payment.</p><Btn tone="secondary" onClick={() => payOffline.mutate()} disabled={payOffline.isPending}>I will pay offline</Btn></div>
            </div>
          )}
          {!a.obligation.payable && a.obligation.status === "issued" && !a.payments.some((p) => ["created", "initiated", "pending", "gateway_verified", "awaiting_evidence", "awaiting_offline_review"].includes(p.status)) && <p className="text-sm text-amber-700 mb-3">Payment is not available right now{cl.approved ? "." : " — your clearance form must be approved first."}</p>}
          {a.payments.length ? a.payments.map((p) => <PaymentBlock key={p.id} p={p} instructions={instr.data?.instructions ?? null} onChanged={refresh} onCancel={() => setCancelId(p.id)} />) : <Empty>No payments yet.</Empty>}
        </Card>
      )}
      {cancelId && (() => {
        const cp = a.payments.find((x) => x.id === cancelId);
        return (
          <Modal title="Cancel this payment?" onClose={() => !cancel.isPending && setCancelId(null)}>
            <p className="text-sm text-gray-700 mb-2">{cp?.method === "online" ? `Your online payment of ${fmtMoney(cp.amount, cp.currency)} will be cancelled.` : "Your offline payment claim will be cancelled."}</p>
            <p className="text-sm text-gray-600 mb-4">{cp?.method === "online" ? "Do not cancel if you have already paid: a completed payment cannot be cancelled here and will be verified instead. You can start a new payment afterwards." : "You can record a new payment afterwards."}</p>
            <div className="flex gap-2 justify-end">
              <Btn tone="secondary" onClick={() => setCancelId(null)} disabled={cancel.isPending}>Keep this payment</Btn>
              <Btn tone="danger" onClick={() => cancel.mutate(cancelId)} disabled={cancel.isPending}>Yes, cancel payment</Btn>
            </div>
          </Modal>
        );
      })()}
    </div>
  );
}

function PaymentBlock({ p, instructions, onChanged, onCancel }: { p: Pay; instructions: string | null; onChanged: () => void; onCancel: () => void }) {
  const file = useRef<HTMLInputElement>(null);
  const [ref, setRef] = useState("");
  const [note, setNote] = useState("");
  const upload = useMutation({
    mutationFn: async (f: File) => { const fd = new FormData(); fd.append("file", f); if (ref) fd.append("declared_reference", ref); if (note) fd.append("note", note); return (await api.post(`/sap/student/payments/${p.id}/evidence`, fd, MULTIPART)).data; },
    onSuccess: () => { toast.success("Proof submitted for review."); setRef(""); setNote(""); if (file.current) file.current.value = ""; onChanged(); }, onError: (e) => errToast(e, "Upload failed."),
  });
  return (
    <div className="border border-gray-200 rounded-xl p-3 mb-3">
      <div className="flex items-center justify-between gap-2 flex-wrap"><div><b>{p.method === "online" ? "Online payment" : "Offline payment"}</b> · {fmtMoney(p.amount, p.currency)} {p.is_simulated && <span className="text-xs text-amber-700">(simulated)</span>}</div><Badge status={p.display_status} map={PAYMENT_STATUS_LABEL} /></div>
      <div className="text-xs text-gray-500">Reference {p.ref} · {fmtDate(p.created_at)}{p.method === "online" && p.expires_at && ["created", "initiated", "pending"].includes(p.status) ? <> · complete before {fmtDate(p.expires_at)}</> : null}</div>
      {p.latest_remark && p.display_status === "returned_for_correction" && <div className="bg-amber-50 border border-amber-200 rounded-lg p-2 text-sm mt-2"><b>Correction requested:</b> {p.latest_remark}</div>}
      {p.status === "rejected" && p.latest_remark && <div className="bg-red-50 border border-red-200 rounded-lg p-2 text-sm mt-2">Rejected: {p.latest_remark}</div>}
      {p.method === "online" && ["initiated", "pending", "created"].includes(p.status) && <a className="text-sm text-[#0D6E6E] underline" href={`/sap/payments/return?ref=${encodeURIComponent(p.ref)}`}>Check payment status</a>}
      {p.method === "offline" && p.status === "awaiting_evidence" && (
        <div className="mt-3">
          <div className="text-sm bg-blue-50 border border-blue-200 rounded-lg p-2 mb-2">{instructions ? <span className="whitespace-pre-line">{instructions}</span> : "The university has not published offline payment instructions yet. Please contact the administrator."}</div>
          <Field label="Receipt / proof (PDF)"><input ref={file} type="file" accept="application/pdf,.pdf" className={inputCls} /></Field>
          <div className="grid md:grid-cols-2 gap-x-3"><Field label="Your reference number (optional)"><input className={inputCls} value={ref} onChange={(e) => setRef(e.target.value)} /></Field><Field label="Note (optional)"><input className={inputCls} value={note} onChange={(e) => setNote(e.target.value)} /></Field></div>
          <div className="flex gap-2"><Btn onClick={() => { const f = file.current?.files?.[0]; if (f) upload.mutate(f); else toast.error("Choose a PDF file first."); }} disabled={upload.isPending}>Submit proof</Btn><Btn tone="secondary" onClick={onCancel}>Cancel this payment</Btn></div>
        </div>
      )}
      {p.method === "online" && p.can_cancel && <div className="mt-2"><Btn tone="secondary" onClick={onCancel}>Cancel this payment</Btn></div>}
      {p.method === "online" && ["expired", "needs_review", "failed", "cancelled", "gateway_verified"].includes(p.status) && p.message && <div className={`${p.under_review ? "bg-red-50 border-red-200" : "bg-amber-50 border-amber-200"} border rounded-lg p-2 text-sm mt-2`}>{p.message}</div>}
      {p.evidence.length > 0 && (
        <Table head={["Proof", "Submitted", "File", "Decision"]}>
          {[...p.evidence].reverse().map((e) => (
            <tr key={e.version} className="border-b border-gray-100"><td className={td}>v{e.version}</td><td className={td}>{fmtDate(e.submitted_at)}</td>
              <td className={td}><button className="text-[#0D6E6E] underline" onClick={() => downloadFile(api, `/sap/student/files/${e.file.id}`, e.file.name)}>{e.file.name}</button></td>
              <td className={td}>{e.review ? <><Badge status={e.review.decision} />{e.review.remark ? <span className="text-xs text-gray-600"> {e.review.remark}</span> : null}</> : <span className="text-xs text-gray-500">Awaiting review</span>}</td></tr>
          ))}
        </Table>
      )}
    </div>
  );
}
