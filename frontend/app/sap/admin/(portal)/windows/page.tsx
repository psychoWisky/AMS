"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { ADMISSION_STATUS_LABEL, fmtDate } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, Field, inputCls, Modal, Table, td } from "@/components/sap/ui";

// SAP Administrator — admission windows (explicitly opened and closed) and explicit eligibility confirmation.
// Closing a window blocks NEW applications only. The candidate list is a review aid: it decides nothing.
const { api } = SAP_PORTALS.admin;

interface Win { id: string; name: string; programme_id: string; batch_id: string; calendar_id: string; ams_semester_id: string | null; status: string; opened_at: string | null; closed_at: string | null; admissions: number; batch_name: string | null; target_term_label: string | null }
interface Named { id: string; name: string }
interface Prog extends Named { level?: string }
interface AmsSem { id: string; name: string; sem_type: string; calendar_id: string; academic_year: string }
interface Batch { id: string; programme_id: string; name: string; status: string }
interface Structure { id: string; programme_id: string; status: string; terms?: { id: string; sequence_no: number; label: string }[] }
interface Cand { student_id: string; name: string; roll: string | null; current_term: { label: string; sequence_no: number } | null; target_term: { label: string } | null; blocks: string[]; warnings: string[]; eligibility: { state: string; reason: string | null } | null; admission_status: string | null;
  standing?: { state: string; f_count: number | null; limit: number | null; result_version: number | null; withheld: boolean | null } | null; standing_basis?: string; is_repeat_student?: boolean; standing_message?: string | null }

// Readable labels for the codes the candidate list can return (AMS academic standing + repeat placement).
const CODE_LABEL: Record<string, string> = {
  standing_repeat: "Exceeds the F-grade limit (must repeat the semester)", standing_unavailable: "Academic standing not available", repeat_awaiting_batch: "Repeat student placed with another batch",
  placement_mismatch: "Repeat placement is for a different term or batch",
};
const codeLabel = (c: string) => CODE_LABEL[c] ?? c.replace(/_/g, " ");

function StandingCell({ c }: { c: Cand }) {
  if (c.standing_basis === "repeat_placement") return <span className="text-xs font-semibold text-purple-700">Repeat placement</span>;
  const s = c.standing;
  if (!s || s.state === "not_applicable") return <span className="text-gray-400">—</span>;
  const tone = s.state === "proceed" ? "bg-green-100 text-green-800" : s.state === "repeat" ? "bg-red-100 text-red-800" : "bg-amber-100 text-amber-800";
  const label = s.state === "proceed" ? "Proceed" : s.state === "repeat" ? "Repeat" : "Unavailable";
  return (
    <div>
      <span className={`inline-block text-xs font-semibold px-2 py-0.5 rounded-full ${tone}`}>{label}</span>
      {s.f_count !== null && <div className="text-xs text-gray-600">F {s.f_count}/{s.limit}{s.result_version ? ` · result v${s.result_version}` : ""}{s.withheld ? " · WH" : ""}</div>}
    </div>
  );
}

export default function WindowsPage() {
  const qc = useQueryClient();
  const [creating, setCreating] = useState(false);
  const [eligFor, setEligFor] = useState<Win | null>(null);
  const [fixFor, setFixFor] = useState<Win | null>(null);
  const sems = useQuery<AmsSem[]>({ queryKey: ["sap", "admin", "ams-semesters"], queryFn: async () => (await api.get("/sap/admin/lookups/ams-semesters")).data });
  const semOf = (id: string | null) => { const s = sems.data?.find((x) => x.id === id); return s ? `${s.name} (${s.academic_year})` : null; };
  const wins = useQuery<Win[]>({ queryKey: ["sap", "admin", "windows"], queryFn: async () => (await api.get("/sap/admin/windows")).data });
  const act = useMutation({
    mutationFn: async ({ id, verb }: { id: string; verb: "open" | "close" }) => (await api.post(`/sap/admin/windows/${id}/${verb}`)).data,
    onSuccess: () => { toast.success("Window updated."); qc.invalidateQueries({ queryKey: ["sap", "admin", "windows"] }); }, onError: (e) => errToast(e, "Could not update the window."),
  });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Admission windows</h1>
      <Card title="Windows" actions={<Btn onClick={() => setCreating(true)}>New window</Btn>}>
        {wins.data?.length ? (
          <Table head={["Window", "Batch", "Target term", "AMS semester", "Status", "Applications", "Opened", ""]}>
            {wins.data.map((w) => (
              <tr key={w.id} className="border-b border-gray-100">
                <td className={td}>{w.name}</td><td className={td}>{w.batch_name}</td><td className={td}>{w.target_term_label}</td>
                <td className={td}>{w.ams_semester_id ? (semOf(w.ams_semester_id) ?? "—") : <span className="text-xs text-amber-700">AMS semester not set{w.status !== "closed" && <> · <button className="underline" onClick={() => setFixFor(w)}>Set</button></>}</span>}</td>
                <td className={td}><Badge status={w.status} /></td>
                <td className={td}>{w.admissions}</td><td className={td}>{fmtDate(w.opened_at)}</td>
                <td className={`${td} flex gap-2 flex-wrap`}>
                  {w.status !== "open" && <Btn onClick={() => act.mutate({ id: w.id, verb: "open" })}>{w.status === "closed" ? "Reopen" : "Open"}</Btn>}
                  {w.status === "open" && <Btn tone="danger" onClick={() => act.mutate({ id: w.id, verb: "close" })}>Close</Btn>}
                  <Btn tone="secondary" onClick={() => setEligFor(w)}>Eligibility</Btn>
                </td>
              </tr>
            ))}
          </Table>
        ) : <Empty>{wins.isLoading ? "Loading…" : "No windows yet."}</Empty>}
        <p className="text-xs text-gray-500 mt-3">There are no automatic dates: a window is open only between an administrator&apos;s Open and Close actions. Closing it never affects existing applications or payments.</p>
      </Card>
      {creating && <CreateWindow onClose={() => setCreating(false)} onDone={() => { setCreating(false); qc.invalidateQueries({ queryKey: ["sap", "admin", "windows"] }); }} />}
      {eligFor && <Eligibility win={eligFor} onClose={() => setEligFor(null)} />}
      {fixFor && <SetSemester win={fixFor} onClose={() => setFixFor(null)} onDone={() => { setFixFor(null); qc.invalidateQueries({ queryKey: ["sap", "admin", "windows"] }); }} />}
    </div>
  );
}

function CreateWindow({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const [f, setF] = useState({ name: "", college_id: "", programme_id: "", calendar_id: "", batch_id: "", target_term_id: "", ams_semester_id: "" });
  const colleges = useQuery<Named[]>({ queryKey: ["sap", "admin", "colleges"], queryFn: async () => (await api.get("/sap/admin/lookups/colleges")).data });
  const progs = useQuery<Prog[]>({ queryKey: ["sap", "admin", "programmes"], queryFn: async () => (await api.get("/sap/admin/lookups/programmes")).data });
  const level = progs.data?.find((p) => p.id === f.programme_id)?.level;
  const needsSem = level === "PG" || level === "PhD";          // Master's / PhD windows must name the AMS semester they admit to (UG: optional)
  const amsSems = useQuery<AmsSem[]>({ queryKey: ["sap", "admin", "ams-semesters", f.calendar_id], enabled: !!f.calendar_id, queryFn: async () => (await api.get("/sap/admin/lookups/ams-semesters", { params: { calendar_id: f.calendar_id } })).data });
  const cals = useQuery<Named[]>({ queryKey: ["sap", "admin", "calendars"], queryFn: async () => (await api.get("/sap/admin/lookups/calendars")).data });
  const batches = useQuery<Batch[]>({ queryKey: ["sap", "admin", "batches", f.programme_id], enabled: !!f.programme_id, queryFn: async () => (await api.get("/sap/admin/batches", { params: { programme_id: f.programme_id } })).data });
  const structs = useQuery<Structure[]>({ queryKey: ["sap", "admin", "structures", f.programme_id], enabled: !!f.programme_id, queryFn: async () => (await api.get("/sap/admin/programme-structures", { params: { programme_id: f.programme_id } })).data });
  const active = structs.data?.find((s) => s.status === "active");
  const terms = useQuery<Structure>({ queryKey: ["sap", "admin", "structure", active?.id], enabled: !!active, queryFn: async () => (await api.get(`/sap/admin/programme-structures/${active!.id}`)).data });
  const create = useMutation({ mutationFn: async () => (await api.post("/sap/admin/windows", { ...f, ams_semester_id: f.ams_semester_id || undefined })).data, onSuccess: () => { toast.success("Window created (draft). Open it when ready."); onDone(); }, onError: (e) => errToast(e, "Could not create the window.") });
  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLSelectElement | HTMLInputElement>) => setF({ ...f, [k]: e.target.value });
  return (
    <Modal title="New admission window" onClose={onClose}>
      <Field label="Name"><input className={inputCls} value={f.name} onChange={set("name")} /></Field>
      <Field label="College"><select className={inputCls} value={f.college_id} onChange={set("college_id")}><option value="">Select…</option>{colleges.data?.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}</select></Field>
      <Field label="Programme"><select className={inputCls} value={f.programme_id} onChange={(e) => setF({ ...f, programme_id: e.target.value, batch_id: "", target_term_id: "" })}><option value="">Select…</option>{progs.data?.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></Field>
      <Field label="Academic year of the semester"><select className={inputCls} value={f.calendar_id} onChange={(e) => setF({ ...f, calendar_id: e.target.value, ams_semester_id: "" })}><option value="">Select…</option>{cals.data?.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}</select></Field>
      <Field label="Original batch"><select className={inputCls} value={f.batch_id} onChange={set("batch_id")}><option value="">Select…</option>{batches.data?.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}</select></Field>
      <Field label="Semester admission is opened for" hint={f.programme_id && !active ? "This programme has no active structure." : undefined}><select className={inputCls} value={f.target_term_id} onChange={set("target_term_id")}><option value="">Select…</option>{terms.data?.terms?.map((t) => <option key={t.id} value={t.id}>{t.sequence_no}. {t.label}</option>)}</select></Field>
      <Field label={needsSem ? "AMS semester this window admits to (required)" : "AMS semester this window admits to (optional)"} hint={needsSem ? "Master's / PhD: the AMS calendar semester of the chosen academic year. It links SAP's term to AMS results and registration, and is checked against the term." : undefined}>
        <select className={inputCls} value={f.ams_semester_id} onChange={set("ams_semester_id")} disabled={!f.calendar_id}><option value="">{f.calendar_id ? "Select…" : "Choose the academic year first"}</option>{amsSems.data?.map((s) => <option key={s.id} value={s.id}>{s.name} ({s.sem_type})</option>)}</select>
      </Field>
      <div className="flex justify-end gap-2"><Btn tone="secondary" onClick={onClose}>Cancel</Btn><Btn onClick={() => create.mutate()} disabled={Object.entries(f).some(([k, v]) => (k !== "ams_semester_id" || needsSem) && !v.trim()) || create.isPending}>Create</Btn></div>
    </Modal>
  );
}

function SetSemester({ win, onClose, onDone }: { win: Win; onClose: () => void; onDone: () => void }) {
  const [sem, setSem] = useState("");
  const sems = useQuery<AmsSem[]>({ queryKey: ["sap", "admin", "ams-semesters", win.calendar_id], queryFn: async () => (await api.get("/sap/admin/lookups/ams-semesters", { params: { calendar_id: win.calendar_id } })).data });
  const save = useMutation({ mutationFn: async () => (await api.put(`/sap/admin/windows/${win.id}/ams-semester`, { ams_semester_id: sem })).data, onSuccess: () => { toast.success("AMS semester saved."); onDone(); }, onError: (e) => errToast(e, "Could not save the AMS semester.") });
  return (
    <Modal title={`AMS semester — ${win.name}`} onClose={onClose}>
      <p className="text-sm text-gray-600 mb-3">This window was created before the AMS link existed. Choose the AMS semester of its academic year that it admits to; the server checks it against the target term.</p>
      <Field label="AMS semester"><select className={inputCls} value={sem} onChange={(e) => setSem(e.target.value)}><option value="">Select…</option>{sems.data?.map((s) => <option key={s.id} value={s.id}>{s.name} ({s.sem_type})</option>)}</select></Field>
      <div className="flex justify-end gap-2"><Btn tone="secondary" onClick={onClose}>Cancel</Btn><Btn onClick={() => save.mutate()} disabled={!sem || save.isPending}>Save</Btn></div>
    </Modal>
  );
}

function Eligibility({ win, onClose }: { win: Win; onClose: () => void }) {
  const qc = useQueryClient();
  const [picked, setPicked] = useState<string[]>([]);
  const [overLimitOnly, setOverLimitOnly] = useState(false);
  const [reason, setReason] = useState("");
  const cands = useQuery<Cand[]>({ queryKey: ["sap", "admin", "candidates", win.id], queryFn: async () => (await api.get(`/sap/admin/windows/${win.id}/candidates`)).data });
  const decide = useMutation({
    mutationFn: async (state: "eligible" | "ineligible") => (await api.post(`/sap/admin/windows/${win.id}/eligibility`, { decisions: picked.map((student_id) => ({ student_id, state, reason: state === "ineligible" ? reason : null })) })).data as { ok_count: number; error_count: number; results: { ok: boolean; detail?: string }[] },
    onSuccess: (d) => { const bad = d.results.find((r) => !r.ok); toast[d.error_count ? "warning" : "success"](`${d.ok_count} updated, ${d.error_count} refused.${bad?.detail ? ` ${bad.detail}` : ""}`); setPicked([]); qc.invalidateQueries({ queryKey: ["sap", "admin"] }); },
    onError: (e) => errToast(e, "Could not save the decisions."),
  });
  const closed = win.status === "closed";
  const shown = (cands.data ?? []).filter((c) => !overLimitOnly || c.standing?.state === "repeat" || c.is_repeat_student);
  const toggle = (id: string) => setPicked((p) => (p.includes(id) ? p.filter((x) => x !== id) : [...p, id]));
  return (
    <Modal title={`Eligibility — ${win.name}`} onClose={onClose} wide>
      {closed && <p className="text-sm text-amber-700 mb-2">This window is closed; eligibility can no longer be changed.</p>}
      <label className="flex items-center gap-2 text-sm mb-2"><input type="checkbox" checked={overLimitOnly} onChange={(e) => setOverLimitOnly(e.target.checked)} /> Exceeds F limit (repeat students)</label>
      {shown.length ? (
        <Table head={["", "Student", "Current term", "Target", "Academic standing", "Notes", "Decision", "Application"]}>
          {shown.map((c) => (
            <tr key={c.student_id} className="border-b border-gray-100">
              <td className={td}><input type="checkbox" aria-label={`Select ${c.name}`} disabled={closed || !!c.admission_status} checked={picked.includes(c.student_id)} onChange={() => toggle(c.student_id)} /></td>
              <td className={td}>{c.name}{c.is_repeat_student && <span className="ml-2 text-xs font-bold px-2 py-0.5 rounded-full bg-purple-100 text-purple-800" data-testid="repeat-badge">Repeat Student</span>}<div className="text-xs text-gray-500">{c.roll}</div></td><td className={td}>{c.current_term?.label ?? "—"}</td><td className={td}>{c.target_term?.label}</td>
              <td className={td}><StandingCell c={c} /></td>
              <td className={td}>{c.blocks.map((b) => <div key={b} className="text-xs text-red-700">{codeLabel(b)}</div>)}{c.warnings.map((w) => <div key={w} className="text-xs text-amber-700">{codeLabel(w)}</div>)}</td>
              <td className={td}>{c.eligibility ? <><Badge status={c.eligibility.state} />{c.eligibility.reason && <div className="text-xs text-gray-500">{c.eligibility.reason}</div>}</> : "—"}</td>
              <td className={td}>{c.admission_status ? <Badge status={c.admission_status} map={ADMISSION_STATUS_LABEL} /> : "—"}</td>
            </tr>
          ))}
        </Table>
      ) : <Empty>{cands.isLoading ? "Loading…" : overLimitOnly ? "No students over the F-grade limit." : "No students with an SAP profile in this batch."}</Empty>}
      {!closed && (
        <div className="mt-3 flex flex-wrap items-end gap-3">
          <Btn onClick={() => decide.mutate("eligible")} disabled={picked.length === 0 || decide.isPending}>Confirm {picked.length} as eligible</Btn>
          <div className="flex-1 min-w-[12rem]"><Field label="Reason (needed to mark ineligible)"><input className={inputCls} value={reason} onChange={(e) => setReason(e.target.value)} /></Field></div>
          <Btn tone="danger" onClick={() => decide.mutate("ineligible")} disabled={picked.length === 0 || !reason.trim() || decide.isPending}>Mark ineligible</Btn>
        </div>
      )}
      <p className="text-xs text-gray-500 mt-2">Only students you confirm here can apply. Objective blockers (inactive account, programme mismatch, no current position) are refused by the server. For Master&apos;s / PhD windows the AMS academic standing (F-grade rule) is recorded for every decision; it blocks only when enforcement is switched on.</p>
    </Modal>
  );
}
