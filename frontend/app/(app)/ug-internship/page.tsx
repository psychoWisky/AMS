"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2, Save, Send, Stethoscope } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/services/api";
import { useRole } from "@/stores/auth.store";

// UG Internship and the final consolidated result. The Controller of Examination forwards the eligible students of a UG programme (every academic obligation cleared,
// including NCC) to the Director, Veterinary Clinical Complex, who records S (Satisfactory) / US (Unsatisfactory) per intern and submits. The CoE may return the batch
// (with a remark), compiles the final result (published year results + internship outcome; the internship never enters the GPA / CGPA) and publishes it. A published batch
// can be re-opened (versioned). A US in the first attempt means one additional internship year; a US in the additional year is UNRESOLVED (pending an AVFU decision) and
// is never shown as complete or failed. Every endpoint authorises independently.

interface Programme { id: string; name: string }
interface Calendar { id: string; academic_year: string }
interface Candidate { student_id: string; name: string; roll: string | null; state: string; eligible: boolean; attempt_no: 1 | 2 | null; reasons: string[] }
interface Batch {
  id: string; program: string | null; academic_year: string | null; title: string | null; status: "with_vcc" | "submitted" | "compiled" | "published"; version: number;
  students: number; forwarded_at: string | null; submitted_at: string | null; returned_remark: string | null; compiled_at: string | null; published_at: string | null;
}
interface RecordRow { id: string; student_id: string; name: string; roll: string | null; attempt_no: number; result: "S" | "US" | null; remark: string | null; entered_at: string | null; final: { status: string; internship_status: string } | null }
interface BatchDetail extends Batch { records: RecordRow[] }

const errText = (e: unknown, fallback = "The request failed.") => {
  const d = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d) && d[0]?.msg) return String(d[0].msg);
  return fallback;
};
const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "—");
const BATCH_STATUS: Record<string, [string, string]> = {
  with_vcc: ["With the VCC Director", "bg-amber-100 text-amber-800"], submitted: ["Submitted to the CoE", "bg-blue-100 text-blue-800"],
  compiled: ["Compiled", "bg-indigo-100 text-indigo-800"], published: ["Published", "bg-green-100 text-green-700"],
};
// The internship states, worded so "internship_unresolved" is never read as complete or failed.
const STATE: Record<string, [string, string]> = {
  none: ["Not started", "text-gray-700"], in_progress: ["Internship in progress", "text-blue-700"], completed: ["Internship completed (Satisfactory)", "text-green-700"],
  repeat_internship: ["Unsatisfactory — one additional internship year", "text-amber-700"],
  internship_unresolved: ["Unsatisfactory in the additional internship year — pending AVFU decision", "text-amber-700 font-semibold"],
};
const StateText = ({ s }: { s: string }) => <span className={STATE[s]?.[1] ?? "text-gray-700"}>{STATE[s]?.[0] ?? s}</span>;
const field = "border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]";
const btn = "inline-flex items-center gap-1.5 px-4 py-2 rounded-xl font-semibold disabled:opacity-50";

function Forward({ onDone }: { onDone: () => void }) {
  const [programId, setProgramId] = useState("");
  const [calendarId, setCalendarId] = useState("");
  const [title, setTitle] = useState("");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const { data: programmes = [] } = useQuery<Programme[]>({ queryKey: ["ug-programmes"], queryFn: async () => (await api.get("/ug/programmes")).data });
  const { data: calendars = [] } = useQuery<Calendar[]>({ queryKey: ["ams-calendars"], queryFn: async () => (await api.get("/academic/calendars")).data });
  const { data: cands = [], isFetching, isError, error } = useQuery<Candidate[]>({
    queryKey: ["ug-intern-eligible", programId], enabled: !!programId,
    queryFn: async () => (await api.get("/ug/internship/eligible", { params: { program_id: programId } })).data,
  });
  const eligible = cands.filter((c) => c.eligible);
  const forward = useMutation({
    mutationFn: async () => (await api.post("/ug/internship/batches", { program_id: programId, calendar_id: calendarId, title: title.trim() || null, student_ids: [...picked] })).data as { id: string; students: number },
    onSuccess: (r) => { toast.success(`${r.students} student(s) forwarded to the VCC Director.`); setPicked(new Set()); setTitle(""); onDone(); },
    onError: (e) => toast.error(errText(e)),
  });
  const toggle = (id: string) => setPicked((p) => { const n = new Set(p); if (n.has(id)) n.delete(id); else n.add(id); return n; });
  return (
    <div className="bg-white rounded-2xl border border-gray-200 p-4 mb-4">
      <h2 className="font-bold text-gray-900 mb-2">Forward eligible students to the VCC Director</h2>
      <div className="flex flex-wrap gap-3 items-center mb-3">
        <select value={programId} onChange={(e) => { setProgramId(e.target.value); setPicked(new Set()); }} className={field} aria-label="UG programme">
          <option value="">UG programme…</option>{programmes.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        <select value={calendarId} onChange={(e) => setCalendarId(e.target.value)} className={field} aria-label="Academic year">
          <option value="">Academic year…</option>{calendars.map((c) => <option key={c.id} value={c.id}>{c.academic_year}</option>)}
        </select>
        <input value={title} onChange={(e) => setTitle(e.target.value)} placeholder="Batch title (optional)" className={field} aria-label="Batch title" />
        <button disabled={!programId || !calendarId || !picked.size || forward.isPending} onClick={() => forward.mutate()} className={`${btn} bg-[#0D6E6E] text-white hover:bg-[#0a5858]`}>
          {forward.isPending ? <Loader2 size={14} className="animate-spin" /> : <Send size={14} />} Forward {picked.size || ""} selected
        </button>
      </div>
      {programId && (isFetching ? <p className="text-gray-600 text-sm"><Loader2 size={14} className="inline animate-spin mr-1" />Loading…</p>
        : isError ? <p className="text-red-600 text-sm">{errText(error)}</p>
        : cands.length === 0 ? <p className="text-gray-600 text-sm">No students in this programme.</p> : (
          <div className="overflow-auto max-h-80 border border-gray-200 rounded-xl">
            <table className="w-full text-sm">
              <thead className="bg-gray-50 sticky top-0"><tr>
                <th className="px-3 py-2 text-left"><input type="checkbox" aria-label="Select all eligible" checked={eligible.length > 0 && eligible.every((c) => picked.has(c.student_id))} onChange={(e) => setPicked(e.target.checked ? new Set(eligible.map((c) => c.student_id)) : new Set())} /></th>
                {["Roll No", "Student", "Internship state", "Eligible", "Attempt", "Reasons"].map((h) => <th key={h} className="px-3 py-2 text-left font-semibold text-gray-700">{h}</th>)}
              </tr></thead>
              <tbody>{cands.map((c) => (
                <tr key={c.student_id} className="border-t border-gray-100">
                  <td className="px-3 py-2"><input type="checkbox" disabled={!c.eligible} checked={picked.has(c.student_id)} onChange={() => toggle(c.student_id)} aria-label={`Select ${c.name}`} /></td>
                  <td className="px-3 py-2 font-mono">{c.roll ?? "—"}</td><td className="px-3 py-2">{c.name}</td><td className="px-3 py-2"><StateText s={c.state} /></td>
                  <td className="px-3 py-2">{c.eligible ? <span className="text-green-700 font-semibold">Yes</span> : "No"}</td>
                  <td className="px-3 py-2">{c.attempt_no ?? "—"}{c.attempt_no === 2 && <span className="text-xs text-gray-500"> (additional year)</span>}</td>
                  <td className="px-3 py-2 text-xs text-gray-700">{c.reasons.join("; ") || "—"}</td>
                </tr>
              ))}</tbody>
            </table>
          </div>
        ))}
    </div>
  );
}

function BatchPanel({ id, role, onChanged }: { id: string; role: string | null; onChanged: () => void }) {
  const qc = useQueryClient();
  const { data: b, isLoading, isError, error } = useQuery<BatchDetail>({ queryKey: ["ug-intern-batch", id], queryFn: async () => (await api.get(`/ug/internship/batches/${id}`)).data });
  const [edits, setEdits] = useState<Record<string, { result: string; remark: string }>>({});
  const [dirty, setDirty] = useState(false);
  const [remark, setRemark] = useState("");
  const [syncedFor, setSyncedFor] = useState<BatchDetail | undefined>(undefined);
  if (b && b !== syncedFor) {
    setSyncedFor(b); setDirty(false);
    setEdits(Object.fromEntries(b.records.map((r) => [r.student_id, { result: r.result ?? "", remark: r.remark ?? "" }])));
  }
  const refresh = () => { qc.invalidateQueries({ queryKey: ["ug-intern-batch", id] }); qc.invalidateQueries({ queryKey: ["ug-intern-eligible"] }); onChanged(); };
  const isVcc = role === "vcc_director";
  const isCoe = role === "controller_of_examination";
  const mk = (path: string, body: unknown, ok: string) => ({
    mutationFn: async () => (await api.post(`/ug/internship/batches/${id}/${path}`, body)).data,
    onSuccess: () => { toast.success(ok); setRemark(""); refresh(); },
    onError: (e: unknown) => toast.error(errText(e)),
  });
  const save = useMutation({
    mutationFn: async () => (await api.put(`/ug/internship/batches/${id}/results`, { entries: b!.records.map((r) => ({ student_id: r.student_id, result: edits[r.student_id]?.result || null, remark: edits[r.student_id]?.remark.trim() || null })) })).data,
    onSuccess: () => { toast.success("Internship results saved."); refresh(); },
    onError: (e) => toast.error(errText(e)),
  });
  const submit = useMutation(mk("submit", undefined, "Submitted to the Controller of Examination."));
  const ret = useMutation(mk("return", { remark: remark.trim() }, "Returned to the VCC Director."));
  const compile = useMutation(mk("compile", undefined, "Final results compiled."));
  const publish = useMutation(mk("publish", undefined, "Final results published."));
  const reopen = useMutation(mk("reopen", { remark: remark.trim() }, "Batch re-opened for correction."));
  const addLate = useMutation(mk("students", {}, "Late eligible students added."));
  if (isLoading) return <div className="py-12 text-center text-gray-600"><Loader2 className="animate-spin inline mr-2" />Loading…</div>;
  if (isError || !b) return <div className="py-12 text-center text-red-600">{errText(error, "Could not load the batch.")}</div>;
  const editable = isVcc && b.status === "with_vcc";
  const busy = save.isPending || submit.isPending || ret.isPending || compile.isPending || publish.isPending || reopen.isPending || addLate.isPending;
  return (
    <div className="bg-white rounded-2xl border border-gray-200 p-5" data-testid="ug-intern-batch">
      <div className="flex flex-wrap justify-between gap-2 mb-3">
        <div>
          <h2 className="text-xl font-bold text-gray-900">{b.title || "Internship batch"} · {b.program ?? "—"} · {b.academic_year ?? "—"}</h2>
          <p className="text-sm text-gray-700 mt-1">Version {b.version} · {b.students} intern(s) · forwarded {when(b.forwarded_at)}{b.submitted_at ? ` · submitted ${when(b.submitted_at)}` : ""}{b.compiled_at ? ` · compiled ${when(b.compiled_at)}` : ""}{b.published_at ? ` · published ${when(b.published_at)}` : ""}</p>
        </div>
        <span className={`self-start px-3 py-1 rounded-full text-sm font-bold ${BATCH_STATUS[b.status]?.[1] ?? ""}`}>{BATCH_STATUS[b.status]?.[0] ?? b.status}</span>
      </div>
      {b.returned_remark && b.status === "with_vcc" && <p className="mb-3 text-sm bg-amber-50 border border-amber-200 text-amber-900 rounded-xl px-3 py-2">Returned / re-opened by the CoE: {b.returned_remark}</p>}

      <div className="flex flex-wrap gap-2 mb-3 items-center">
        {editable && <>
          <button disabled={!dirty || busy} onClick={() => save.mutate()} className={`${btn} bg-[#0D6E6E] text-white`}>{save.isPending ? <Loader2 size={14} className="animate-spin" /> : <Save size={14} />} Save results</button>
          <button disabled={dirty || busy} onClick={() => submit.mutate()} title={dirty ? "Save your changes first" : undefined} className={`${btn} bg-indigo-600 text-white`}><Send size={14} /> Submit to the CoE</button>
          {dirty && <span className="text-sm text-amber-700 font-semibold">Unsaved changes</span>}
        </>}
        {isCoe && b.status === "with_vcc" && <button disabled={busy} onClick={() => addLate.mutate()} className={`${btn} border border-[#0D6E6E] text-[#0D6E6E]`}>Add late eligible students</button>}
        {isCoe && (b.status === "submitted" || b.status === "compiled") && <button disabled={busy} onClick={() => compile.mutate()} className={`${btn} bg-[#0D6E6E] text-white`}>{b.status === "compiled" ? "Recompile" : "Compile final result"}</button>}
        {isCoe && b.status === "compiled" && <button disabled={busy} onClick={() => publish.mutate()} className={`${btn} bg-green-600 text-white`}>Publish</button>}
        {isCoe && (b.status === "submitted" || b.status === "published") && <>
          <input value={remark} onChange={(e) => setRemark(e.target.value)} placeholder={b.status === "submitted" ? "Remark to return to the Director" : "Remark to re-open for correction"} className={`${field} w-72`} aria-label="Remark" />
          {b.status === "submitted" && <button disabled={busy || !remark.trim()} onClick={() => ret.mutate()} className={`${btn} border border-red-300 text-red-700`}>Return to the Director</button>}
          {b.status === "published" && <button disabled={busy || !remark.trim()} onClick={() => reopen.mutate()} className={`${btn} border border-red-300 text-red-700`}>Re-open (new version)</button>}
        </>}
      </div>

      <div className="overflow-auto max-h-[55vh] border border-gray-200 rounded-xl">
        <table className="w-full text-sm">
          <thead className="bg-gray-50 sticky top-0"><tr>{["Roll No", "Student", "Attempt", "Result", "Remark", "Entered", "Final result"].map((h) => <th key={h} className="px-3 py-2 text-left font-semibold text-gray-700">{h}</th>)}</tr></thead>
          <tbody>{b.records.map((r) => {
            const ed = edits[r.student_id] ?? { result: "", remark: "" };
            const set = (patch: Partial<typeof ed>) => { setEdits((p) => ({ ...p, [r.student_id]: { ...ed, ...patch } })); setDirty(true); };
            return (
              <tr key={r.id} className="border-t border-gray-100">
                <td className="px-3 py-2 font-mono">{r.roll ?? "—"}</td><td className="px-3 py-2">{r.name}</td>
                <td className="px-3 py-2">{r.attempt_no}{r.attempt_no === 2 && <span className="text-xs text-gray-500"> (additional year)</span>}</td>
                <td className="px-3 py-2">{editable
                  ? <select value={ed.result} onChange={(e) => set({ result: e.target.value })} className="border border-gray-200 rounded-md px-2 py-1" aria-label={`Result for ${r.name}`}>
                      <option value="">Not entered</option><option value="S">S (Satisfactory)</option><option value="US">US (Unsatisfactory)</option>
                    </select>
                  : r.result === "S" ? <span className="text-green-700 font-semibold">Satisfactory</span> : r.result === "US" ? <span className="text-amber-700 font-semibold">Unsatisfactory</span> : "—"}</td>
                <td className="px-3 py-2">{editable ? <input value={ed.remark} onChange={(e) => set({ remark: e.target.value })} className="border border-gray-200 rounded-md px-2 py-1 w-48" aria-label={`Remark for ${r.name}`} /> : r.remark ?? "—"}</td>
                <td className="px-3 py-2 text-xs">{when(r.entered_at)}</td>
                <td className="px-3 py-2">{r.final ? <><StateText s={r.final.internship_status} /><span className="block text-xs text-gray-500">{r.final.status}</span></> : "—"}</td>
              </tr>
            );
          })}</tbody>
        </table>
      </div>
    </div>
  );
}

export default function UgInternshipPage() {
  const qc = useQueryClient();
  const role = useRole();
  const [openId, setOpenId] = useState<string | null>(null);
  const { data: status, isLoading: statusLoading } = useQuery<{ enabled: boolean }>({ queryKey: ["ug-intern-status"], queryFn: async () => (await api.get("/ug/internship/status")).data });
  const enabled = !!status?.enabled;
  const { data: batches = [], isLoading, isError, error } = useQuery<Batch[]>({ queryKey: ["ug-intern-batches"], enabled, queryFn: async () => (await api.get("/ug/internship/batches")).data });
  const refresh = () => qc.invalidateQueries({ queryKey: ["ug-intern-batches"] });
  const th = "text-left px-4 py-3 font-semibold text-gray-700";
  return (
    <div className="p-6 w-full">
      <div className="mb-6">
        <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><Stethoscope size={24} className="text-[#0D6E6E]" />UG Internship</h1>
        <p className="text-gray-700 text-base mt-1">The Controller of Examination forwards eligible students to the Director, Veterinary Clinical Complex, who records Satisfactory / Unsatisfactory. The CoE then compiles and publishes the final consolidated result (the internship is not part of the GPA / CGPA).</p>
      </div>
      {statusLoading ? <div className="py-12 text-center text-gray-600"><Loader2 className="animate-spin inline mr-2" />Loading…</div>
        : !enabled ? <div className="bg-white rounded-2xl border border-gray-200 py-14 text-center text-gray-700" data-testid="ug-intern-disabled">The UG internship module is not enabled.</div>
        : <>
          {role === "controller_of_examination" && <Forward onDone={refresh} />}
          <div className="bg-white rounded-2xl border border-gray-200 overflow-auto max-h-[40vh] mb-4">
            {isLoading ? <div className="flex items-center justify-center py-12 text-gray-600"><Loader2 className="animate-spin mr-2" />Loading…</div>
              : isError ? <div className="text-center py-12 text-red-600">{errText(error, "Could not load the batches.")}</div>
              : batches.length === 0 ? <div className="text-center py-12 text-gray-600">No internship batches yet.</div>
              : (
                <table className="w-full text-sm">
                  <thead className="bg-gray-50 border-b border-gray-200 sticky top-0 z-10"><tr>{["Batch", "Programme", "Academic year", "Interns", "Status", "Version", "Forwarded", ""].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
                  <tbody>{batches.map((b, i) => (
                    <tr key={b.id} className={openId === b.id ? "bg-[#E6F4F4]" : i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                      <td className="px-4 py-3">{b.title || "—"}</td><td className="px-4 py-3">{b.program ?? "—"}</td><td className="px-4 py-3">{b.academic_year ?? "—"}</td>
                      <td className="px-4 py-3">{b.students}</td>
                      <td className="px-4 py-3"><span className={`px-2 py-0.5 rounded-full text-xs font-bold ${BATCH_STATUS[b.status]?.[1] ?? ""}`}>{BATCH_STATUS[b.status]?.[0] ?? b.status}</span></td>
                      <td className="px-4 py-3">v{b.version}</td><td className="px-4 py-3 text-xs">{when(b.forwarded_at)}</td>
                      <td className="px-4 py-3"><button onClick={() => setOpenId(b.id)} className="px-3 py-1.5 text-sm font-semibold text-[#0D6E6E] border border-[#0D6E6E] rounded-lg hover:bg-[#E6F4F4]">Open</button></td>
                    </tr>
                  ))}</tbody>
                </table>
              )}
          </div>
          {openId && <BatchPanel key={openId} id={openId} role={role} onChanged={refresh} />}
        </>}
    </div>
  );
}
