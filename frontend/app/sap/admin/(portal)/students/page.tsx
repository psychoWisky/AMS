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
  const [tab, setTab] = useState<"students" | "mapping">("students");
  const progs = useQuery<Programme[]>({ queryKey: ["sap", "admin", "programmes"], queryFn: async () => (await api.get("/sap/admin/lookups/programmes")).data });
  const list = useQuery<{ total: number; items: Row[] }>({
    queryKey: ["sap", "admin", "students", q, programme, assigned],
    queryFn: async () => (await api.get("/sap/admin/students", { params: { q: q || undefined, programme_id: programme || undefined, assigned: assigned === "" ? undefined : assigned === "yes", limit: 100 } })).data,
  });
  const toggle = (id: string) => setSelected((s) => (s.includes(id) ? s.filter((x) => x !== id) : [...s, id]));

  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-3">Students</h1>
      <div className="flex gap-2 mb-4" role="tablist">
        {([["students", "Students"], ["mapping", "AMS semester mapping"]] as const).map(([k, l]) => (
          <button key={k} role="tab" aria-selected={tab === k} onClick={() => setTab(k)} className={`px-3 py-1.5 rounded-full text-sm ${tab === k ? "bg-[#0D6E6E] text-white" : "bg-white border border-gray-300"}`}>{l}</button>
        ))}
      </div>
      {tab === "mapping" ? <MappingSection /> : (<>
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
      </>)}
    </div>
  );
}

// ── AMS semester mapping (Master's / PhD) ───────────────────────────────────────────────────────────────────────────────────────────────────────
// Each student's current SAP position is linked to ONE AMS calendar semester. Nothing is guessed: an administrator chooses it, and the server checks it against the
// student's programme, academic year and term. The registration gate and the F-grade standing need it, so unresolved rows must be cleared before enforcement is switched on.
interface MapRow { student_id: string; name: string; roll: string | null; programme: string; programme_level: string; batch: string; current_term: { label: string } | null; ams_semester_id: string | null; ams_semester: string | null; status: string }
interface Readiness { standing_enforced: boolean; registration_gate_enabled: boolean; students_in_scope: number; students_unmapped: number; open_windows_in_scope: number; open_windows_unmapped: number; ready_for_enforcement: boolean }
interface MapDetail {
  student: { id: string; name: string; roll: string | null; in_scope: boolean }; current_term: { label: string } | null; mapping: { ams_semester_id: string; ams_semester: string | null } | null;
  history: { id: string; term: string | null; cause: string; is_current: boolean; effective_from: string | null; ams_semester: string | null }[];
  candidates: { id: string; name: string; sem_type: string; academic_year: string; compatible: boolean; problems: string[] }[];
}

function MappingSection() {
  const [q, setQ] = useState("");
  const [programme, setProgramme] = useState("");
  const [batch, setBatch] = useState("");
  const [onlyUnmapped, setOnlyUnmapped] = useState(true);
  const [open, setOpen] = useState<{ id: string; readOnly: boolean } | null>(null);
  const ready = useQuery<Readiness>({ queryKey: ["sap", "admin", "integration", "readiness"], queryFn: async () => (await api.get("/sap/admin/integration/readiness")).data });
  const progs = useQuery<(Programme & { level?: string })[]>({ queryKey: ["sap", "admin", "programmes"], queryFn: async () => (await api.get("/sap/admin/lookups/programmes")).data });
  const batches = useQuery<Batch[]>({ queryKey: ["sap", "admin", "batches", programme], enabled: !!programme, queryFn: async () => (await api.get("/sap/admin/batches", { params: { programme_id: programme } })).data });
  const list = useQuery<{ items: MapRow[] }>({
    queryKey: ["sap", "admin", "integration", "mapping", q, programme, batch, onlyUnmapped],
    queryFn: async () => (await api.get("/sap/admin/integration/mapping", { params: { q: q || undefined, programme_id: programme || undefined, batch_id: batch || undefined, only_unmapped: onlyUnmapped, limit: 200 } })).data,
  });
  const r = ready.data;
  const clear = !!r && r.students_unmapped === 0 && r.open_windows_unmapped === 0;
  return (
    <>
      <div data-testid="mapping-readiness" className={`rounded-2xl border p-4 mb-5 text-sm ${clear ? "bg-green-50 border-green-200 text-green-900" : "bg-amber-50 border-amber-300 text-amber-900"}`}>
        {r ? (
          <>
            <p className="font-semibold mb-1">{clear ? "Every Master's / PhD position and open window is mapped." : "Some Master's / PhD positions or windows are not mapped to an AMS semester yet."}</p>
            <p>Students without a mapping: <b>{r.students_unmapped}</b> of {r.students_in_scope} · Open windows without an AMS semester: <b>{r.open_windows_unmapped}</b> of {r.open_windows_in_scope}.</p>
            <p className="mt-1">Academic-standing enforcement is <b>{r.standing_enforced ? "ON" : "off"}</b> and the registration gate is <b>{r.registration_gate_enabled ? "ON" : "off"}</b>. Switch them on only when both counts above are 0 — until then a student without a mapping would be refused (fail closed).</p>
          </>
        ) : <p>{ready.isLoading ? "Checking…" : "The readiness report could not be loaded."}</p>}
      </div>
      <Card title="AMS semester mapping">
        <div className="grid md:grid-cols-4 gap-x-4">
          <Field label="Search"><input className={inputCls} value={q} onChange={(e) => setQ(e.target.value)} placeholder="Name, e-mail or roll number" /></Field>
          <Field label="Programme"><select className={inputCls} value={programme} onChange={(e) => { setProgramme(e.target.value); setBatch(""); }}><option value="">All Master&apos;s / PhD</option>{progs.data?.filter((p) => p.level === "PG" || p.level === "PhD").map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></Field>
          <Field label="Batch"><select className={inputCls} value={batch} onChange={(e) => setBatch(e.target.value)} disabled={!programme}><option value="">All</option>{batches.data?.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}</select></Field>
          <label className="flex items-center gap-2 text-sm mt-7"><input type="checkbox" checked={onlyUnmapped} onChange={(e) => setOnlyUnmapped(e.target.checked)} /> Only unmapped</label>
        </div>
        {list.data?.items.length ? (
          <Table head={["Student", "Programme · Batch", "Current term", "AMS semester", ""]}>
            {list.data.items.map((s) => (
              <tr key={s.student_id} className="border-b border-gray-100">
                <td className={td}>{s.name}<div className="text-xs text-gray-500">{s.roll}</div></td>
                <td className={td}>{s.programme} ({s.programme_level})<div className="text-xs text-gray-500">{s.batch}</div></td>
                <td className={td}>{s.current_term?.label ?? "—"}</td>
                <td className={td}>{s.ams_semester ?? (s.status === "no_position" ? <span className="text-xs text-gray-500">No SAP position</span> : <span className="text-xs text-amber-700 font-semibold">Not mapped</span>)}</td>
                <td className={`${td} flex gap-2`}>
                  {s.status !== "no_position" && <Btn onClick={() => setOpen({ id: s.student_id, readOnly: false })}>{s.ams_semester ? "Change" : "Map"}</Btn>}
                  {s.ams_semester && <Btn tone="secondary" onClick={() => setOpen({ id: s.student_id, readOnly: true })}>View</Btn>}
                </td>
              </tr>
            ))}
          </Table>
        ) : <Empty>{list.isLoading ? "Loading…" : onlyUnmapped ? "Every listed student is mapped." : "No Master's / PhD students with a SAP profile match."}</Empty>}
        <p className="text-xs text-gray-500 mt-2">Only Master&apos;s and PhD students appear here; UG students are not covered by the F-grade rule or the registration gate.</p>
      </Card>
      {open && <MapDialog id={open.id} readOnly={open.readOnly} onClose={() => setOpen(null)} />}
    </>
  );
}

function MapDialog({ id, readOnly, onClose }: { id: string; readOnly: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const [sem, setSem] = useState("");
  const [reason, setReason] = useState("");
  const d = useQuery<MapDetail>({ queryKey: ["sap", "admin", "integration", "mapping-detail", id], queryFn: async () => (await api.get(`/sap/admin/students/${id}/semester-mapping`)).data });
  const save = useMutation({
    mutationFn: async () => (await api.put(`/sap/admin/students/${id}/semester-mapping`, { ams_semester_id: sem, reason })).data as MapDetail,
    onSuccess: (data) => { toast.success("AMS semester saved."); setSem(""); setReason(""); qc.setQueryData(["sap", "admin", "integration", "mapping-detail", id], data); qc.invalidateQueries({ queryKey: ["sap", "admin", "integration"] }); },
    onError: (e) => errToast(e, "Could not save the mapping."),
  });
  const x = d.data;
  return (
    <Modal title={x ? `AMS semester — ${x.student.name}` : "AMS semester"} onClose={onClose} wide>
      {x && (
        <>
          <p className="text-sm text-gray-700 mb-3">Roll {x.student.roll ?? "—"} · Current term <b>{x.current_term?.label ?? "—"}</b> · Mapped to <b>{x.mapping?.ams_semester ?? "nothing yet"}</b></p>
          {!readOnly && (
            <div className="border border-gray-200 rounded-xl p-3 mb-4">
              <p className="text-sm font-semibold mb-1">Choose the AMS semester this position covers</p>
              <div className="max-h-52 overflow-y-auto space-y-1 mb-2">
                {x.candidates.map((c) => (
                  <label key={c.id} className={`flex items-start gap-2 text-sm ${c.compatible ? "" : "text-gray-400"}`}>
                    <input type="radio" name="ams-sem" disabled={!c.compatible} checked={sem === c.id} onChange={() => setSem(c.id)} />
                    <span>{c.name} ({c.sem_type}) · {c.academic_year}{!c.compatible && <span className="block text-xs text-red-700">{c.problems.join(" ")}</span>}</span>
                  </label>
                ))}
                {!x.candidates.length && <Empty>No AMS semesters are available.</Empty>}
              </div>
              <Field label="Reason (required)"><textarea className={inputCls} rows={2} value={reason} onChange={(e) => setReason(e.target.value)} /></Field>
              <Btn onClick={() => save.mutate()} disabled={!sem || !reason.trim() || save.isPending}>Save mapping</Btn>
            </div>
          )}
          <h4 className="font-semibold mb-1">Position history</h4>
          <Table head={["Term", "Cause", "From", "AMS semester"]}>
            {x.history.map((h) => (
              <tr key={h.id} className="border-b border-gray-100"><td className={td}>{h.term}{h.is_current && <span className="ml-1"><Badge status="active" map={{ active: "current" }} /></span>}</td><td className={td}>{h.cause.replace(/_/g, " ")}</td>
                <td className={td}>{fmtDate(h.effective_from)}</td><td className={td}>{h.ams_semester ?? "—"}</td></tr>
            ))}
          </Table>
        </>
      )}
    </Modal>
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
