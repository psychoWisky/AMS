"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { ADMISSION_STATUS_LABEL, fmtDate } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, Field, inputCls, Modal, Table, td } from "@/components/sap/ui";

// SAP Administrator — students: reviewed batch/structure/term assignment (preview, then confirm), current position, progression history,
// individual progression correction (reason mandatory) and batch-correction REQUESTS (a different administrator approves them).
const { api } = SAP_PORTALS.admin;

interface Programme { id: string; name: string }
interface Batch { id: string; programme_id: string; name: string; status: string }
interface Structure { id: string; programme_id: string; name: string; version: number; status: string; terms?: { id: string; sequence_no: number; label: string }[] }
interface Row { id: string; name: string; email: string; roll: string | null; is_active: boolean; profile: { batch_id: string; batch_name: string | null; structure_id: string } | null; current_term: { id: string; label: string; sequence_no: number } | null }
interface PreviewRow { student_id: string; name: string | null; roll: string | null; ok: boolean; errors: string[] }

export default function StudentsPage() {
  const qc = useQueryClient();
  const [q, setQ] = useState("");
  const [programme, setProgramme] = useState("");
  const [assigned, setAssigned] = useState("");
  const [selected, setSelected] = useState<string[]>([]);
  const [assigning, setAssigning] = useState(false);
  const [detail, setDetail] = useState<string | null>(null);
  const progs = useQuery<Programme[]>({ queryKey: ["sap", "admin", "programmes"], queryFn: async () => (await api.get("/sap/admin/lookups/programmes")).data });
  const list = useQuery<{ total: number; items: Row[] }>({
    queryKey: ["sap", "admin", "students", q, programme, assigned],
    queryFn: async () => (await api.get("/sap/admin/students", { params: { q: q || undefined, programme_id: programme || undefined, assigned: assigned === "" ? undefined : assigned === "yes", limit: 100 } })).data,
  });
  const toggle = (id: string) => setSelected((s) => (s.includes(id) ? s.filter((x) => x !== id) : [...s, id]));

  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Students</h1>
      <Card title="Students and academic position" actions={<Btn onClick={() => setAssigning(true)} disabled={selected.length === 0}>Assign selected ({selected.length})</Btn>}>
        <div className="grid md:grid-cols-3 gap-x-4">
          <Field label="Search"><input className={inputCls} value={q} onChange={(e) => setQ(e.target.value)} placeholder="Name, e-mail or roll number" /></Field>
          <Field label="Programme (AMS)"><select className={inputCls} value={programme} onChange={(e) => setProgramme(e.target.value)}><option value="">All</option>{progs.data?.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></Field>
          <Field label="SAP profile"><select className={inputCls} value={assigned} onChange={(e) => setAssigned(e.target.value)}><option value="">All</option><option value="yes">Assigned</option><option value="no">Not yet assigned</option></select></Field>
        </div>
        {list.data?.items.length ? (
          <Table head={["", "Student", "Roll", "Batch", "Current term", ""]}>
            {list.data.items.map((s) => (
              <tr key={s.id} className="border-b border-gray-100">
                <td className={td}>{!s.profile && <input type="checkbox" aria-label={`Select ${s.name}`} checked={selected.includes(s.id)} onChange={() => toggle(s.id)} />}</td>
                <td className={td}>{s.name}<div className="text-xs text-gray-500">{s.email}{s.is_active ? "" : " · inactive"}</div></td><td className={td}>{s.roll ?? "—"}</td>
                <td className={td}>{s.profile?.batch_name ?? <Badge status="not_submitted" map={{ not_submitted: "Not assigned" }} />}</td><td className={td}>{s.current_term?.label ?? "—"}</td>
                <td className={td}><Btn tone="secondary" onClick={() => setDetail(s.id)}>Open</Btn></td>
              </tr>
            ))}
          </Table>
        ) : <Empty>{list.isLoading ? "Loading…" : "No students match."}</Empty>}
        {list.data && <p className="text-xs text-gray-500 mt-2">{list.data.total} student(s). A student&apos;s AMS programme must match the batch&apos;s programme.</p>}
      </Card>
      {assigning && <AssignDialog studentIds={selected} programmes={progs.data ?? []} onClose={() => setAssigning(false)} onDone={() => { setAssigning(false); setSelected([]); qc.invalidateQueries({ queryKey: ["sap", "admin", "students"] }); }} />}
      {detail && <StudentDetail id={detail} onClose={() => setDetail(null)} />}
    </div>
  );
}

function AssignDialog({ studentIds, programmes, onClose, onDone }: { studentIds: string[]; programmes: Programme[]; onClose: () => void; onDone: () => void }) {
  const [programmeId, setProgrammeId] = useState("");
  const [batchId, setBatchId] = useState("");
  const [structureId, setStructureId] = useState("");
  const [termId, setTermId] = useState("");
  const [preview, setPreview] = useState<PreviewRow[] | null>(null);
  const batches = useQuery<Batch[]>({ queryKey: ["sap", "admin", "batches", programmeId], enabled: !!programmeId, queryFn: async () => (await api.get("/sap/admin/batches", { params: { programme_id: programmeId } })).data });
  const structures = useQuery<Structure[]>({ queryKey: ["sap", "admin", "structures", programmeId], enabled: !!programmeId, queryFn: async () => (await api.get("/sap/admin/programme-structures", { params: { programme_id: programmeId } })).data });
  const detail = useQuery<Structure>({ queryKey: ["sap", "admin", "structure", structureId], enabled: !!structureId, queryFn: async () => (await api.get(`/sap/admin/programme-structures/${structureId}`)).data });
  const body = { items: studentIds.map((student_id) => ({ student_id })), batch_id: batchId, structure_id: structureId, term_id: termId };
  const doPreview = useMutation({ mutationFn: async () => (await api.post("/sap/admin/students/assignments/preview", body)).data as { rows: PreviewRow[] }, onSuccess: (d) => setPreview(d.rows), onError: (e) => errToast(e, "Preview failed.") });
  const doConfirm = useMutation({
    mutationFn: async () => (await api.post("/sap/admin/students/assignments/confirm", body)).data as { ok_count: number; error_count: number },
    onSuccess: (d) => { toast.success(`${d.ok_count} assigned, ${d.error_count} refused.`); onDone(); }, onError: (e) => errToast(e, "Assignment failed."),
  });
  const ready = !!(batchId && structureId && termId);
  return (
    <Modal title="Assign original batch and starting term" onClose={onClose} wide>
      <div className="grid md:grid-cols-2 gap-x-4">
        <Field label="Programme"><select className={inputCls} value={programmeId} onChange={(e) => { setProgrammeId(e.target.value); setBatchId(""); setStructureId(""); setTermId(""); setPreview(null); }}><option value="">Select…</option>{programmes.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></Field>
        <Field label="Original batch"><select className={inputCls} value={batchId} onChange={(e) => { setBatchId(e.target.value); setPreview(null); }}><option value="">Select…</option>{batches.data?.filter((b) => b.status === "active").map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}</select></Field>
        <Field label="Structure (active)"><select className={inputCls} value={structureId} onChange={(e) => { setStructureId(e.target.value); setTermId(""); setPreview(null); }}><option value="">Select…</option>{structures.data?.filter((s) => s.status === "active").map((s) => <option key={s.id} value={s.id}>{s.name} v{s.version}</option>)}</select></Field>
        <Field label="Current term of these students"><select className={inputCls} value={termId} onChange={(e) => { setTermId(e.target.value); setPreview(null); }}><option value="">Select…</option>{detail.data?.terms?.map((t) => <option key={t.id} value={t.id}>{t.sequence_no}. {t.label}</option>)}</select></Field>
      </div>
      {preview && (
        <Table head={["Student", "Result"]}>
          {preview.map((r) => <tr key={r.student_id} className="border-b border-gray-100"><td className={td}>{r.name ?? r.student_id}<div className="text-xs text-gray-500">{r.roll}</div></td>
            <td className={td}>{r.ok ? <Badge status="eligible" map={{ eligible: "Ready" }} /> : <span className="text-red-700 text-xs">{r.errors.join(" ")}</span>}</td></tr>)}
        </Table>
      )}
      <div className="flex justify-end gap-2 mt-3">
        <Btn tone="secondary" onClick={onClose}>Cancel</Btn>
        <Btn tone="secondary" onClick={() => doPreview.mutate()} disabled={!ready || doPreview.isPending}>Preview</Btn>
        <Btn onClick={() => doConfirm.mutate()} disabled={!ready || !preview || !preview.some((r) => r.ok) || doConfirm.isPending}>Confirm assignment</Btn>
      </div>
      <p className="text-xs text-gray-500 mt-2">Every row is re-validated on the server when you confirm; a refused row never blocks the others.</p>
    </Modal>
  );
}

interface Detail {
  id: string; name: string; email: string; roll: string | null;
  profile: { batch_id: string; batch_name: string | null; structure_id: string; programme_id: string } | null; current_term: { id: string; label: string } | null;
  progression_history: { id: string; term: string | null; cause: string; is_current: boolean; effective_from: string; effective_to: string | null; reason: string | null }[];
  admissions: { id: string; status: string; applied_at: string }[];
}

function StudentDetail({ id, onClose }: { id: string; onClose: () => void }) {
  const qc = useQueryClient();
  const [correcting, setCorrecting] = useState(false);
  const [batchReq, setBatchReq] = useState(false);
  const d = useQuery<Detail>({ queryKey: ["sap", "admin", "student", id], queryFn: async () => (await api.get(`/sap/admin/students/${id}`)).data });
  const struct = useQuery<Structure>({ queryKey: ["sap", "admin", "structure", d.data?.profile?.structure_id], enabled: !!d.data?.profile, queryFn: async () => (await api.get(`/sap/admin/programme-structures/${d.data!.profile!.structure_id}`)).data });
  const batches = useQuery<Batch[]>({ queryKey: ["sap", "admin", "batches", d.data?.profile?.programme_id], enabled: !!d.data?.profile, queryFn: async () => (await api.get("/sap/admin/batches", { params: { programme_id: d.data!.profile!.programme_id } })).data });
  const [termId, setTermId] = useState("");
  const [reason, setReason] = useState("");
  const [toBatch, setToBatch] = useState("");
  const correct = useMutation({
    mutationFn: async () => (await api.post(`/sap/admin/students/${id}/progression/correct`, { term_id: termId, reason })).data,
    onSuccess: () => { toast.success("Progression corrected."); setCorrecting(false); setReason(""); qc.invalidateQueries({ queryKey: ["sap", "admin"] }); }, onError: (e) => errToast(e, "Correction failed."),
  });
  const requestBatch = useMutation({
    mutationFn: async () => (await api.post("/sap/admin/batch-corrections", { student_id: id, to_batch_id: toBatch, reason })).data,
    onSuccess: () => { toast.success("Correction requested. A different administrator must approve it."); setBatchReq(false); setReason(""); qc.invalidateQueries({ queryKey: ["sap", "admin", "corrections"] }); }, onError: (e) => errToast(e, "Request failed."),
  });
  return (
    <Modal title={d.data ? d.data.name : "Student"} onClose={onClose} wide>
      {d.data && (
        <>
          <p className="text-sm text-gray-700 mb-3">{d.data.email} · Roll {d.data.roll ?? "—"} · Batch <b>{d.data.profile?.batch_name ?? "not assigned"}</b> · Current term <b>{d.data.current_term?.label ?? "—"}</b></p>
          {d.data.profile && (
            <div className="flex gap-2 mb-4"><Btn tone="secondary" onClick={() => { setCorrecting(true); setBatchReq(false); }}>Correct current term</Btn><Btn tone="secondary" onClick={() => { setBatchReq(true); setCorrecting(false); }}>Request batch correction</Btn></div>
          )}
          {correcting && (
            <div className="border border-gray-200 rounded-xl p-3 mb-4">
              <Field label="New current term"><select className={inputCls} value={termId} onChange={(e) => setTermId(e.target.value)}><option value="">Select…</option>{struct.data?.terms?.map((t) => <option key={t.id} value={t.id}>{t.sequence_no}. {t.label}</option>)}</select></Field>
              <Field label="Reason (required)"><textarea className={inputCls} rows={2} value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
              <Btn onClick={() => correct.mutate()} disabled={!termId || !reason.trim() || correct.isPending}>Apply correction</Btn>
            </div>
          )}
          {batchReq && (
            <div className="border border-gray-200 rounded-xl p-3 mb-4">
              <Field label="Correct batch"><select className={inputCls} value={toBatch} onChange={(e) => setToBatch(e.target.value)}><option value="">Select…</option>{batches.data?.filter((b) => b.status === "active" && b.id !== d.data!.profile!.batch_id).map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}</select></Field>
              <Field label="Reason (required)"><textarea className={inputCls} rows={2} value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
              <Btn onClick={() => requestBatch.mutate()} disabled={!toBatch || !reason.trim() || requestBatch.isPending}>Request correction</Btn>
            </div>
          )}
          <h4 className="font-semibold mb-1">Progression history</h4>
          <Table head={["Term", "Cause", "From", "To", "Reason"]}>
            {d.data.progression_history.map((h) => (
              <tr key={h.id} className="border-b border-gray-100"><td className={td}>{h.term}{h.is_current && <span className="ml-1"><Badge status="active" map={{ active: "current" }} /></span>}</td><td className={td}>{h.cause.replace(/_/g, " ")}</td>
                <td className={td}>{fmtDate(h.effective_from)}</td><td className={td}>{fmtDate(h.effective_to)}</td><td className={td}>{h.reason ?? "—"}</td></tr>
            ))}
          </Table>
          <h4 className="font-semibold mt-4 mb-1">Admissions</h4>
          {d.data.admissions.length ? d.data.admissions.map((a) => <div key={a.id} className="text-sm py-1"><Badge status={a.status} map={ADMISSION_STATUS_LABEL} /> <span className="text-gray-500 ml-2">{fmtDate(a.applied_at)}</span></div>) : <Empty>No admissions.</Empty>}
        </>
      )}
    </Modal>
  );
}
