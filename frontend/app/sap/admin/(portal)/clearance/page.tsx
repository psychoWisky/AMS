"use client";
import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { CLEARANCE_STATUS_LABEL, fmtDate } from "@/lib/sap/format";
import { Badge, Btn, Card, downloadFile, Empty, errToast, Field, inputCls, Modal, RemarkDialog, Table, td } from "@/components/sap/ui";

// SAP Administrator — clearance review queue, full submission/review history, approve / return (remark mandatory) / REOPEN an approved
// clearance (remark mandatory), and the prescribed AVFU form as a versioned file template.
// The client defaults to JSON; multipart must be declared so axios sends the FormData (boundary added automatically).
const MULTIPART = { headers: { "Content-Type": "multipart/form-data" } };
const { api } = SAP_PORTALS.admin;

interface QItem { case_id: string; status: string; admission_id: string; admission_status: string; updated_at: string; student: { id: string; name: string; roll: string | null } }
interface Hist { id: string; version: number; student_note: string | null; submitted_at: string; file: { id: string; name: string; size_bytes: number }; reviews: { id: string; decision: string; remark: string | null; reviewed_at: string; reviewed_by: string }[] }
interface CaseDetail { case_id: string; status: string; admission_status: string; student: { name: string; roll: string | null; email: string }; history: Hist[] }
interface Tpl { id: string; window_id: string | null; version: number; is_active: boolean; note: string | null; published_at: string; file: { id: string; name: string } }

const FILTERS = [["", "Awaiting review"], ["returned_for_correction", "Returned for correction"], ["approved", "Approved"], ["not_submitted", "Not submitted"]] as const;

export default function ClearancePage() {
  const [status, setStatus] = useState("");
  const [open, setOpen] = useState<string | null>(null);
  const queue = useQuery<{ total: number; items: QItem[] }>({ queryKey: ["sap", "admin", "clearance", status], queryFn: async () => (await api.get("/sap/admin/clearance", { params: status ? { status } : {} })).data });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Clearance review</h1>
      <Card title="Cases" actions={<select aria-label="Filter" className={`${inputCls} !w-auto`} value={status} onChange={(e) => setStatus(e.target.value)}>{FILTERS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}</select>}>
        {queue.data?.items.length ? (
          <Table head={["Student", "Clearance", "Admission", "Updated", ""]}>
            {queue.data.items.map((i) => (
              <tr key={i.case_id} className="border-b border-gray-100"><td className={td}>{i.student.name}<div className="text-xs text-gray-500">{i.student.roll}</div></td>
                <td className={td}><Badge status={i.status} map={CLEARANCE_STATUS_LABEL} /></td><td className={td}><Badge status={i.admission_status} /></td><td className={td}>{fmtDate(i.updated_at)}</td>
                <td className={td}><Btn onClick={() => setOpen(i.case_id)}>Review</Btn></td></tr>
            ))}
          </Table>
        ) : <Empty>{queue.isLoading ? "Loading…" : "Nothing here."}</Empty>}
      </Card>
      <Templates />
      {open && <CaseModal id={open} onClose={() => setOpen(null)} />}
    </div>
  );
}

function CaseModal({ id, onClose }: { id: string; onClose: () => void }) {
  const qc = useQueryClient();
  const [dlg, setDlg] = useState<"return" | "reopen" | "approve" | null>(null);
  const d = useQuery<CaseDetail>({ queryKey: ["sap", "admin", "clearance-case", id], queryFn: async () => (await api.get(`/sap/admin/clearance/${id}`)).data });
  const act = useMutation({
    mutationFn: async ({ verb, remark }: { verb: "approve" | "return" | "reopen"; remark: string }) => (await api.post(`/sap/admin/clearance/${id}/${verb}`, { remark: remark || null })).data,
    onSuccess: () => { toast.success("Recorded."); qc.invalidateQueries({ queryKey: ["sap", "admin"] }); }, onError: (e) => errToast(e, "The action failed."),
  });
  const status = d.data?.status;
  return (
    <Modal title={d.data ? `Clearance — ${d.data.student.name}` : "Clearance"} onClose={onClose} wide>
      {d.data && (
        <>
          <p className="text-sm text-gray-700 mb-3"><Badge status={status} map={CLEARANCE_STATUS_LABEL} /> · admission <Badge status={d.data.admission_status} /></p>
          <div className="flex gap-2 mb-4">
            {(status === "submitted" || status === "resubmitted") && (<><Btn onClick={() => setDlg("approve")}>Approve</Btn><Btn tone="danger" onClick={() => setDlg("return")}>Return for correction</Btn></>)}
            {status === "approved" && <Btn tone="danger" onClick={() => setDlg("reopen")}>Reopen approved clearance</Btn>}
          </div>
          {d.data.history.length ? [...d.data.history].reverse().map((h) => (
            <div key={h.id} className="border border-gray-200 rounded-xl p-3 mb-3">
              <div className="flex items-center justify-between gap-2">
                <div><b>Version {h.version}</b> <span className="text-xs text-gray-500">submitted {fmtDate(h.submitted_at)}</span>{h.student_note && <div className="text-xs text-gray-600">Student note: {h.student_note}</div>}</div>
                <Btn tone="secondary" onClick={() => downloadFile(api, `/sap/admin/files/${h.file.id}`, h.file.name)}>View / download PDF</Btn>
              </div>
              {h.reviews.map((r) => <div key={r.id} className="text-sm mt-2"><Badge status={r.decision} /> <span className="text-gray-500">{fmtDate(r.reviewed_at)}</span>{r.remark && <div className="text-gray-800">&ldquo;{r.remark}&rdquo;</div>}</div>)}
              {h.reviews.length === 0 && <p className="text-xs text-amber-700 mt-2">Awaiting review.</p>}
            </div>
          )) : <Empty>The student has not uploaded the clearance form yet.</Empty>}
        </>
      )}
      {dlg === "approve" && <RemarkDialog title="Approve clearance" prompt="Remark" optional confirmLabel="Approve" onClose={() => setDlg(null)} onSubmit={(remark) => act.mutateAsync({ verb: "approve", remark })} />}
      {dlg === "return" && <RemarkDialog title="Return for correction" prompt="What must the student correct?" confirmLabel="Return to student" onClose={() => setDlg(null)} onSubmit={(remark) => act.mutateAsync({ verb: "return", remark })} />}
      {dlg === "reopen" && <RemarkDialog title="Reopen approved clearance" prompt="Why is the approval being reopened?" confirmLabel="Reopen" onClose={() => setDlg(null)} onSubmit={(remark) => act.mutateAsync({ verb: "reopen", remark })} />}
    </Modal>
  );
}

function Templates() {
  const qc = useQueryClient();
  const fileRef = useRef<HTMLInputElement>(null);
  const [windowId, setWindowId] = useState("");
  const [note, setNote] = useState("");
  const tpls = useQuery<Tpl[]>({ queryKey: ["sap", "admin", "templates"], queryFn: async () => (await api.get("/sap/admin/clearance-templates")).data });
  const wins = useQuery<{ id: string; name: string }[]>({ queryKey: ["sap", "admin", "windows"], queryFn: async () => (await api.get("/sap/admin/windows")).data });
  const upload = useMutation({
    mutationFn: async (file: File) => { const fd = new FormData(); fd.append("file", file); if (windowId) fd.append("window_id", windowId); if (note) fd.append("note", note); return (await api.post("/sap/admin/clearance-templates", fd, MULTIPART)).data; },
    onSuccess: () => { toast.success("Template published."); setNote(""); if (fileRef.current) fileRef.current.value = ""; qc.invalidateQueries({ queryKey: ["sap", "admin", "templates"] }); }, onError: (e) => errToast(e, "Upload failed."),
  });
  return (
    <Card title="Prescribed clearance form (template)">
      <p className="text-sm text-gray-600 mb-3">Upload AVFU&apos;s prescribed form as a PDF. Students download it, complete it and upload their copy. The form&apos;s fields are not modelled here.</p>
      <div className="grid md:grid-cols-3 gap-x-4">
        <Field label="Applies to"><select className={inputCls} value={windowId} onChange={(e) => setWindowId(e.target.value)}><option value="">All windows (default)</option>{wins.data?.map((w) => <option key={w.id} value={w.id}>{w.name}</option>)}</select></Field>
        <Field label="Note"><input className={inputCls} value={note} onChange={(e) => setNote(e.target.value)} /></Field>
        <Field label="PDF file"><input ref={fileRef} type="file" accept="application/pdf,.pdf" className={inputCls} /></Field>
      </div>
      <Btn onClick={() => { const f = fileRef.current?.files?.[0]; if (f) upload.mutate(f); else toast.error("Choose a PDF first."); }} disabled={upload.isPending}>Publish new version</Btn>
      {tpls.data?.length ? (
        <div className="mt-4"><Table head={["Scope", "Version", "Active", "Published", "Note", ""]}>
          {tpls.data.map((t) => (
            <tr key={t.id} className="border-b border-gray-100"><td className={td}>{t.window_id ? "One window" : "Default"}</td><td className={td}>v{t.version}</td><td className={td}>{t.is_active ? <Badge status="active" /> : <Badge status="retired" />}</td>
              <td className={td}>{fmtDate(t.published_at)}</td><td className={td}>{t.note ?? "—"}</td><td className={td}><Btn tone="secondary" onClick={() => downloadFile(api, `/sap/admin/files/${t.file.id}`, t.file.name)}>Download</Btn></td></tr>
          ))}
        </Table></div>
      ) : null}
    </Card>
  );
}
