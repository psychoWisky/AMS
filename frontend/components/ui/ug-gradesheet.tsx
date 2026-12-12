"use client";
import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2, Save } from "lucide-react";
import { api } from "@/services/api";
import { apiErrorMessage, type GradesheetDetail } from "@/components/ui/gradesheet-parts";

// UG gradesheet pieces: a fixed marks grid (attendance, 3 internal tests, 2 practicals, 2 external theory papers) and the "generate" dialog. The server calculates every
// figure (best-two internal /20, practical /40, theory /60, total /100, percentage, numerical grade point) and the outcome status: pass, F, P (attendance 60% or below -
// the course is repeated with the next batch) or AB (authorised absence - a Make-up gradesheet). There is never an alphabetical grade.

const T_CODES = ["it1", "it2", "it3", "pr1", "pr2"];
const COE_CODES = ["th1", "th2"];
const NAMES: Record<string, string> = { it1: "Internal 1", it2: "Internal 2", it3: "Internal 3", pr1: "Practical 1", pr2: "Practical 2", th1: "Theory Paper 1", th2: "Theory Paper 2" };
const cell = "border border-gray-300 px-2 py-2 text-center";
const inp = "w-20 border border-gray-200 rounded-md px-2 py-1 text-center focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:bg-gray-100";
const parseNum = (v: string): number | null => (v.trim() === "" ? null : Number(v));
type Absent = "" | "authorized" | "unauthorized";
const STATUS_STYLE: Record<string, string> = { pass: "bg-green-100 text-green-700", F: "bg-red-100 text-red-700", P: "bg-amber-100 text-amber-800", AB: "bg-blue-100 text-blue-800", pending: "bg-gray-100 text-gray-600" };
const STATUS_TEXT: Record<string, string> = { pass: "Pass", F: "F", P: "P (attendance)", AB: "AB (absent, authorised)", pending: "—" };
const StatusChip = ({ status }: { status?: string }) => <span className={`inline-flex px-2 py-0.5 rounded-full text-xs font-bold ${STATUS_STYLE[status ?? "pending"]}`}>{STATUS_TEXT[status ?? "pending"]}</span>;

function Chip({ ok, label }: { ok: boolean | null | undefined; label: string }) {
  if (ok === null || ok === undefined) return <span className="text-gray-400">—</span>;
  return <span className={`inline-flex px-2 py-0.5 rounded-full text-xs font-bold ${ok ? "bg-green-100 text-green-700" : "bg-red-100 text-red-700"}`}>{label}: {ok ? "Pass" : "Fail"}</span>;
}

export function UgMarksGrid({ d, sheetId, onSaved, onDirty }: { d: GradesheetDetail; sheetId: string; onSaved: () => void; onDirty: (v: boolean) => void }) {
  const mk = () => Object.fromEntries(d.entries.map((e) => [e.student_id, Object.fromEntries([...T_CODES, ...COE_CODES].map((c) => [c, e.component_marks[c] == null ? "" : String(e.component_marks[c])]))]));
  const mkAtt = () => Object.fromEntries(d.entries.map((e) => [e.student_id, e.attendance_percent == null ? "" : String(e.attendance_percent)]));
  const mkAbs = () => Object.fromEntries(d.entries.map((e) => [e.student_id, (e.absent_type ?? (e.is_absent ? "unauthorized" : "")) as Absent]));
  const [marks, setMarks] = useState<Record<string, Record<string, string>>>(mk);
  const [att, setAtt] = useState<Record<string, string>>(mkAtt);
  const [absent, setAbsent] = useState<Record<string, Absent>>(mkAbs);
  const [dirty, setDirty] = useState(false);
  const [syncedFor, setSyncedFor] = useState(d);
  if (d !== syncedFor) { setSyncedFor(d); setMarks(mk()); setAtt(mkAtt()); setAbsent(mkAbs()); setDirty(false); }
  const [showConv, setShowConv] = useState(false);
  const maxOf = (code: string) => d.structure.components.find((c) => c.code === code)?.max_marks ?? (code.startsWith("it") ? 30 : code.startsWith("th") ? 100 : 20);
  const canTeacher = d.permissions.can_edit_data;
  const canCoe = !!d.permissions.can_enter_theory;
  const touch = () => { setDirty(true); onDirty(true); };
  const set = (sid: string, code: string, v: string) => { setMarks((p) => ({ ...p, [sid]: { ...p[sid], [code]: v } })); touch(); };
  // P is decided by the teacher's attendance (60% or below); a P or absent student has no marks to enter. The server decides authoritatively.
  const isP = (sid: string) => att[sid] !== "" && att[sid] != null && Number(att[sid]) <= 60;
  const noMarks = (sid: string) => isP(sid);       // an absent student's earned marks are still entered: a make-up repeats only what was missed

  const save = useMutation({
    // one request, URL and body chosen first: two different api.put calls in a ternary give incompatible AxiosResponse types for useMutation
    mutationFn: () => {
      const url = canCoe ? `/ug/gradesheets/${sheetId}/theory-marks` : `/grading/sheets/${sheetId}/entries`;
      const entries: Record<string, unknown>[] = d.entries.map((e) => canCoe
        ? { student_id: e.student_id, ...Object.fromEntries(COE_CODES.filter((c) => !e.carried_components?.includes(c)).map((c) => [c, parseNum(marks[e.student_id][c])])) }
        : { student_id: e.student_id, attendance_percent: parseNum(att[e.student_id] ?? ""), is_absent: absent[e.student_id] !== "", absent_type: absent[e.student_id] || null,
            component_marks: Object.fromEntries(T_CODES.filter((c) => !e.carried_components?.includes(c)).map((c) => [c, parseNum(marks[e.student_id][c])])) });
      return api.put(url, { entries });
    },
    onSuccess: () => { toast.success(canCoe ? "Theory marks saved." : "Gradesheet saved."); setDirty(false); onDirty(false); onSaved(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not save the marks.")),
  });

  const input = (sid: string, code: string, editable: boolean, e: GradesheetDetail["entries"][number]) => {
    const retained = !!e.carried_components?.includes(code);       // a supplementary / make-up repeats only the failed or missed components; the rest is read-only
    const open = editable && !retained && !(canTeacher && COE_CODES.indexOf(code) < 0 && noMarks(sid)) && !(canCoe && e.ug?.status === "P");
    return (
      <td key={code} className={cell}>
        {open ? <input type="number" min={0} max={maxOf(code)} step="0.01" value={marks[sid]?.[code] ?? ""} aria-label={`${NAMES[code]} for ${e.student_name ?? "student"}`} onChange={(ev) => set(sid, code, ev.target.value)} className={inp} />
          : <>{e.component_marks[code] == null ? "—" : String(e.component_marks[code])}{retained && <span className="block text-[10px] text-gray-500" title="Retained from the earlier approved attempt">retained</span>}</>}
      </td>
    );
  };
  return (
    <div data-testid="ug-grid">
      <div className="flex items-center justify-between mb-3">
        <p className="text-sm text-gray-700">Best two of the three internal tests (each /{maxOf("it1")} → /10) count for 20 · each practical (/{maxOf("pr1")}) → /20 · each theory paper (/{maxOf("th1")}) → /20 (converted figures to 3 decimals). Pass: Theory ≥ {d.ug?.theory_pass_marks ?? 30}/60 <b>and</b> Practical ≥ {+(40 * Number(d.ug?.practical_pass_marks ?? Number(d.ug?.practical_max?.pr1 ?? 60) / 2) / Number(d.ug?.practical_max?.pr1 ?? 60)).toFixed(2)}/40 (both practicals added) — independently. Attendance of 60% or below = <b>P</b> (the course is repeated with the next batch); an authorised absence = <b>AB</b> (Make-up gradesheet).</p>
        {(canTeacher || canCoe) && (
          <div className="flex items-center gap-3">
            {canCoe && <button type="button" onClick={() => setShowConv((v) => !v)} className="px-3 py-2 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl font-semibold hover:bg-[#E6F4F4]">{showConv ? "Hide" : "Show"} conversion</button>}
            {dirty && <span className="text-sm text-amber-700 font-semibold">Unsaved changes</span>}
            <button onClick={() => save.mutate()} disabled={save.isPending || !dirty} className="inline-flex items-center gap-2 px-4 py-2 bg-[#0D6E6E] text-white rounded-xl font-semibold hover:bg-[#0a5858] disabled:opacity-50">
              {save.isPending ? <Loader2 size={16} className="animate-spin" /> : <Save size={16} />} {canCoe ? "Save Theory Marks" : "Save Gradesheet"}
            </button>
          </div>
        )}
      </div>
      <div className="overflow-auto max-h-[70vh]">
        <table className="w-full text-sm border-collapse">
          <thead className="bg-gray-50 sticky top-0 z-10">
            <tr>
              <th className={cell} rowSpan={2}>SL NO</th><th className={cell} rowSpan={2}>Roll No</th><th className={`${cell} text-left`} rowSpan={2}>Name</th>
              <th className={cell} rowSpan={2}>Attendance %</th><th className={cell} rowSpan={2}>Absent</th>
              <th className={cell} colSpan={4}>Internal assessment</th><th className={cell} colSpan={3}>Practical</th><th className={cell} colSpan={3}>External theory</th>
              <th className={cell} rowSpan={2}>Theory (60)</th><th className={cell} rowSpan={2}>Total (100)</th><th className={cell} rowSpan={2}>Percent</th><th className={cell} rowSpan={2}>Grade point</th><th className={cell} rowSpan={2}>Outcome</th>
            </tr>
            <tr>
              {["it1", "it2", "it3"].map((c) => <th key={c} className={cell}>{NAMES[c]} ({maxOf(c)})</th>)}<th className={cell}>Best two (20)</th>
              {["pr1", "pr2"].map((c) => <th key={c} className={cell}>{NAMES[c]} ({maxOf(c)})</th>)}<th className={cell}>Practical (40)</th>
              {COE_CODES.map((c) => <th key={c} className={cell}>{NAMES[c]} ({maxOf(c)})</th>)}<th className={cell}>Papers (40)</th>
            </tr>
          </thead>
          <tbody>
            {d.entries.map((e, i) => {
              const u = e.ug;
              return (
                <tr key={e.id} className={i % 2 === 0 ? "bg-white" : "bg-gray-50/60"}>
                  <td className={cell}>{i + 1}</td><td className={`${cell} font-mono`}>{e.student_roll ?? "—"}</td><td className={`${cell} text-left`}>{e.student_name ?? "—"}</td>
                  <td className={cell}>{canTeacher
                    ? <input type="number" min={0} max={100} step="0.01" value={att[e.student_id] ?? ""} aria-label={`Attendance % for ${e.student_name ?? "student"}`} onChange={(ev) => { setAtt((p) => ({ ...p, [e.student_id]: ev.target.value })); touch(); }} className={inp} />
                    : e.attendance_percent == null ? "—" : String(e.attendance_percent)}</td>
                  <td className={cell}>{canTeacher
                    ? <select value={absent[e.student_id] ?? ""} aria-label={`Absence of ${e.student_name ?? "student"}`} onChange={(ev) => { setAbsent((p) => ({ ...p, [e.student_id]: ev.target.value as Absent })); touch(); }} className="border border-gray-200 rounded-md px-1 py-1 text-sm">
                        <option value="">Present</option><option value="authorized">Authorised (AB)</option><option value="unauthorized">Unauthorised (F)</option>
                      </select>
                    : e.absent_type === "authorized" ? "Authorised" : e.is_absent ? "Unauthorised" : "—"}</td>
                  {["it1", "it2", "it3"].map((c) => input(e.student_id, c, canTeacher, e))}
                  <td className={`${cell} font-semibold`}>{u?.internal_20 ?? "—"}</td>
                  {["pr1", "pr2"].map((c) => input(e.student_id, c, canTeacher, e))}
                  <td className={cell}><span className="font-semibold">{u?.practical_40 ?? "—"}</span> <Chip ok={u?.practical_pass} label="≥20" /></td>
                  {COE_CODES.map((c) => input(e.student_id, c, canCoe, e))}
                  <td className={`${cell} font-semibold`}>{u?.theory_papers_40 ?? "—"}</td>
                  <td className={cell}><span className="font-semibold">{u?.theory_60 ?? "—"}</span> <Chip ok={u?.theory_pass} label="≥30" /></td>
                  <td className={`${cell} font-semibold`}>{u?.total_100 ?? "—"}</td>
                  <td className={cell}>{u?.percent ?? "—"}</td><td className={`${cell} font-semibold`}>{u?.grade_point ?? "—"}</td>
                  <td className={cell}><StatusChip status={u?.status} /></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      {showConv && canCoe && <UgConversion sheetId={sheetId} />}
    </div>
  );
}

// A UG NON-CREDIT course (grading_mode "su", e.g. NCC): no marks. The teacher records the attendance and, per student, an absence (authorised AB / unauthorised F) or S / US.
// Attendance 60% or below is P (no S / US); an absent student has no S / US. The server decides authoritatively; the outcome shown here only previews it.
const UG_SU_LABEL: Record<string, string> = { S: "S (Satisfactory)", US: "US (Unsatisfactory)" };
export function UgSuGrid({ d, sheetId, onSaved, onDirty }: { d: GradesheetDetail; sheetId: string; onSaved: () => void; onDirty: (v: boolean) => void }) {
  const current = (e: GradesheetDetail["entries"][number]) => (e.grade_letter === "S" || e.grade_letter === "US" ? e.grade_letter : e.ug?.status === "S" || e.ug?.status === "US" ? e.ug.status : "");
  const mk = () => Object.fromEntries(d.entries.map((e) => [e.student_id, current(e)]));
  const [grades, setGrades] = useState<Record<string, string>>(mk);
  const mkAtt = () => Object.fromEntries(d.entries.map((e) => [e.student_id, e.attendance_percent == null ? "" : String(e.attendance_percent)]));
  const mkAbs = () => Object.fromEntries(d.entries.map((e) => [e.student_id, (e.absent_type ?? (e.is_absent ? "unauthorized" : "")) as Absent]));
  const [att, setAtt] = useState<Record<string, string>>(mkAtt);
  const [absent, setAbsent] = useState<Record<string, Absent>>(mkAbs);
  const [dirty, setDirty] = useState(false);
  const [syncedFor, setSyncedFor] = useState(d);
  if (d !== syncedFor) { setSyncedFor(d); setGrades(mk()); setAtt(mkAtt()); setAbsent(mkAbs()); setDirty(false); }
  const editable = d.permissions.can_edit_data;
  const touch = () => { setDirty(true); onDirty(true); };
  const lowAtt = (sid: string) => att[sid] !== "" && att[sid] != null && Number(att[sid]) <= 60;
  const outcome = (sid: string, g: string) => absent[sid] === "authorized" ? "AB" : absent[sid] === "unauthorized" ? "F" : att[sid] === "" || att[sid] == null ? "" : lowAtt(sid) ? "P" : g;
  const save = useMutation({
    mutationFn: () => api.put(`/grading/sheets/${sheetId}/entries`, { entries: d.entries.map((e) => ({ student_id: e.student_id, attendance_percent: parseNum(att[e.student_id] ?? ""), is_absent: absent[e.student_id] !== "", absent_type: absent[e.student_id] || null,
      su_grade: absent[e.student_id] !== "" || lowAtt(e.student_id) ? null : grades[e.student_id] || null })) }),
    onSuccess: () => { toast.success("Gradesheet saved."); setDirty(false); onDirty(false); onSaved(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not save the gradesheet.")),
  });
  return (
    <div data-testid="ug-su-grid">
      <div className="flex items-center justify-between mb-3">
        <p className="text-sm text-gray-700">Non-credit course — enter the attendance, then <b>S</b> (Satisfactory) or <b>US</b> (Unsatisfactory). Attendance 60% or below is <b>P</b> (no S / US needed); an absent student has no S / US (unauthorised = F, authorised = AB). No marks or grade point; not counted in the GPA.</p>
        {editable && (
          <div className="flex items-center gap-3">
            {dirty && <span className="text-sm text-amber-700 font-semibold">Unsaved changes</span>}
            <button onClick={() => save.mutate()} disabled={save.isPending || !dirty} className="inline-flex items-center gap-2 px-4 py-2 bg-[#0D6E6E] text-white rounded-xl font-semibold hover:bg-[#0a5858] disabled:opacity-50">
              {save.isPending ? <Loader2 size={16} className="animate-spin" /> : <Save size={16} />} Save Gradesheet
            </button>
          </div>
        )}
      </div>
      <div className="overflow-auto max-h-[70vh]">
        <table className="w-full text-sm border-collapse">
          <thead className="bg-gray-50 sticky top-0 z-10"><tr>{["SL NO", "Roll No", "Name", "Attendance %", "Absent", "Grade (S / US)", "Outcome"].map((h) => <th key={h} className={cell}>{h}</th>)}</tr></thead>
          <tbody>
            {d.entries.map((e, i) => {
              const g = editable ? grades[e.student_id] ?? "" : current(e);
              const locked = absent[e.student_id] !== "" || lowAtt(e.student_id);
              const out = editable ? outcome(e.student_id, g) : e.ug?.status && e.ug.status !== "pending" ? e.ug.status : "";
              return (
                <tr key={e.id} className={i % 2 === 0 ? "bg-white" : "bg-gray-50/60"}>
                  <td className={cell}>{i + 1}</td><td className={`${cell} font-mono`}>{e.student_roll ?? "—"}</td><td className={`${cell} text-left`}>{e.student_name ?? "—"}</td>
                  <td className={cell}>{editable
                    ? <input type="number" min={0} max={100} step="0.01" value={att[e.student_id] ?? ""} aria-label={`Attendance % for ${e.student_name ?? "student"}`} onChange={(ev) => { setAtt((p) => ({ ...p, [e.student_id]: ev.target.value })); touch(); }}
                        className="w-24 border border-gray-200 rounded-md px-2 py-1 focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                    : e.attendance_percent == null ? "—" : String(e.attendance_percent)}</td>
                  <td className={cell}>{editable
                    ? <select value={absent[e.student_id] ?? ""} aria-label={`Absence of ${e.student_name ?? "student"}`} onChange={(ev) => { setAbsent((p) => ({ ...p, [e.student_id]: ev.target.value as Absent })); touch(); }} className="border border-gray-200 rounded-md px-2 py-1">
                        <option value="">Present</option><option value="authorized">Authorised (AB)</option><option value="unauthorized">Unauthorised (F)</option>
                      </select>
                    : e.absent_type === "authorized" ? "Authorised" : e.is_absent ? "Unauthorised" : "—"}</td>
                  <td className={cell}>
                    {editable && !locked ? (
                      <select value={g} onChange={(ev) => { setGrades((p) => ({ ...p, [e.student_id]: ev.target.value })); touch(); }} aria-label={`Grade for ${e.student_name ?? "student"}`}
                        className="border border-gray-200 rounded-md px-2 py-1 focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                        <option value="">Select…</option>{Object.entries(UG_SU_LABEL).map(([k, l]) => <option key={k} value={k}>{l}</option>)}
                      </select>
                    ) : <span className="text-gray-400">{locked ? "not needed" : g ? UG_SU_LABEL[g] : "—"}</span>}
                  </td>
                  <td className={cell}><span className={`font-bold ${out === "US" || out === "F" ? "text-red-600" : out === "P" ? "text-amber-700" : out === "AB" ? "text-blue-700" : "text-[#0D6E6E]"}`}>{out || "—"}</span></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

interface ConvRow { student_id: string; student_name: string; student_roll: string | null; components: Record<string, { raw: string; raw_max: string; converted: string; converted_max: string } | null> }

// The Controller of Examination's conversion facility: every entered raw mark beside its converted value (3 decimals) and the prescribed converted maximum. It previews the formula the calculation already uses; it never changes a mark or a rule.
function UgConversion({ sheetId }: { sheetId: string }) {
  const { data } = useQuery<{ entries: ConvRow[] }>({ queryKey: ["ug-conversion", sheetId], staleTime: 0, refetchOnMount: "always", queryFn: async () => (await api.get(`/ug/gradesheets/${sheetId}/conversion`)).data });
  const codes = ["it1", "it2", "it3", "pr1", "pr2", "th1", "th2"];
  return (
    <div className="mt-4 border border-gray-200 rounded-2xl p-4" data-testid="ug-conversion">
      <h3 className="font-bold text-gray-900 mb-2">Conversion to the prescribed maxima</h3>
      <div className="overflow-auto max-h-64">
        <table className="w-full text-sm border-collapse">
          <thead className="bg-gray-50"><tr><th className={cell}>Roll No</th><th className={`${cell} text-left`}>Name</th>{codes.map((c) => <th key={c} className={cell}>{NAMES[c]}</th>)}</tr></thead>
          <tbody>{(data?.entries ?? []).map((r) => (
            <tr key={r.student_id}><td className={`${cell} font-mono`}>{r.student_roll ?? "—"}</td><td className={`${cell} text-left`}>{r.student_name}</td>
              {codes.map((c) => { const v = r.components[c]; return <td key={c} className={cell}>{v ? <>{v.raw}/{v.raw_max} → <b>{v.converted}</b>/{v.converted_max}</> : "—"}</td>; })}</tr>
          ))}</tbody>
        </table>
      </div>
    </div>
  );
}

// Generate a UG gradesheet: a fixed structure, so the choices are the type and - for a New sheet - the raw maximum of the two practicals and the pass mark of a practical
// (AVFU has not fixed them). A Revised sheet is the supplementary examination of F courses (within the F limit); a Make-up sheet is for authorised absence (AB). The server
// puts only the eligible students on them. A P course is repeated with the next batch's New gradesheet.
// `su` (UG non-credit, decided by the server): an S / US sheet - no components, so no practical maximum / pass marks and no components to repeat are asked or sent.
export function UgCreateModal({ offeringId, su = false, onClose, onSaved }: { offeringId: string; su?: boolean; onClose: () => void; onSaved: (id: string) => void }) {
  const [type, setType] = useState<"new" | "revised" | "make_up">("new");
  const [pmax, setPmax] = useState("60");      // AVFU: a practical is marked out of 60 (converted to 20); the teacher may change it
  const [ppass, setPpass] = useState("");
  const [imax, setImax] = useState("30");      // raw maximum of each internal test (converted to 10)
  const [tmax, setTmax] = useState("100");     // raw maximum of each theory paper (converted to 20; marks entered later by the CoE)
  const [tpass, setTpass] = useState("30");    // Theory pass mark out of 60 (best-two internal 20 + papers 40)
  const isNew = type === "new";                // a Revised / Make-up sheet keeps the earlier gradesheet's maxima and pass marks (server-enforced)
  const valid = su || !isNew || ((ppass.trim() === "" || (Number(ppass) >= 0 && Number(ppass) <= 40)) && Number(imax) > 0 && Number(pmax) > 0 && Number(tmax) > 0 && Number(tpass) > 0 && Number(tpass) <= 60);
  const [repeat, setRepeat] = useState<string[]>([]);
  const create = useMutation({
    mutationFn: async () => (await api.post("/grading/sheets", su
      ? { offering_id: offeringId, gradesheet_type: type }
      : { offering_id: offeringId, gradesheet_type: type,
          ...(isNew ? { ug_internal_max: Number(imax), ug_practical_max: Number(pmax), ug_theory_max: Number(tmax), ug_theory_pass_marks: Number(tpass), ...(ppass.trim() === "" ? {} : { ug_practical_pass_marks: Math.round((Number(ppass) * Number(pmax)) / 40 * 10000) / 10000 }) } : {}),
          ...(!isNew && repeat.length ? { ug_repeat_components: { "*": repeat } } : {}) })).data.id as string,
    onSuccess: (id) => { toast.success("UG gradesheet created."); onSaved(id); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not create the gradesheet.")),
  });
  const field = "w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]";
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md p-6 max-h-[90vh] overflow-y-auto">
        <h3 className="text-xl font-bold text-gray-900 mb-1">Generate UG Gradesheet</h3>
        <p className="text-sm text-gray-700 mb-4">{su
          ? "Non-credit course: each student is graded S (Satisfactory) or US (Unsatisfactory). No marks, practicals or theory papers; not counted in the GPA."
          : "Attendance, 3 internal tests (best two count, each converted to 10), 2 practicals (each converted to 20) and 2 theory papers (each converted to 20, entered later by the Controller of Examination). The maximum marks below are prefilled with the defaults; change them if your examinations differ."}</p>
        <label className="block text-base font-semibold text-gray-700 mb-1">Gradesheet type</label>
        <select value={type} onChange={(e) => setType(e.target.value as typeof type)} className={field} aria-label="Gradesheet type">
          <option value="new">New — all enrolled students not yet on a gradesheet</option>
          <option value="revised">{su ? "Revised — students graded US (clears an outstanding US)" : "Revised — supplementary examination of F courses"}</option>
          <option value="make_up">Make up — authorised absence (AB)</option>
        </select>
        {!su && type !== "new" && (
          <fieldset className="mt-3">
            <legend className="block text-base font-semibold text-gray-700 mb-1">Components to repeat</legend>
            <p className="text-xs text-gray-500 mb-1">Only the component(s) the student failed or missed are repeated; every other approved mark is retained. {type === "make_up" ? "Leave empty to repeat exactly the missed components." : "Required for a supplementary examination."} The practical maximum and pass marks of the earlier gradesheet are kept.</p>
            <div className="flex flex-wrap gap-x-4 gap-y-1">
              {Object.entries(NAMES).map(([c, n]) => (
                <label key={c} className="inline-flex items-center gap-1.5 text-sm"><input type="checkbox" checked={repeat.includes(c)} onChange={(ev) => setRepeat((r) => (ev.target.checked ? [...r, c] : r.filter((x) => x !== c)))} />{n}</label>
              ))}
            </div>
          </fieldset>
        )}
        {!su && isNew && (<>
          <label className="block text-base font-semibold text-gray-700 mb-1 mt-3" htmlFor="ug-imax">Maximum marks of each internal test</label>
          <input id="ug-imax" type="number" min={1} step="0.01" value={imax} onChange={(e) => setImax(e.target.value)} className={field} />
          <p className="text-xs text-gray-500 mt-1">Applies to all 3 internal tests; each is converted to a score out of 10.</p>
          <label className="block text-base font-semibold text-gray-700 mb-1 mt-3" htmlFor="ug-pmax">Maximum marks of each practical</label>
          <input id="ug-pmax" type="number" min={1} step="0.01" value={pmax} onChange={(e) => setPmax(e.target.value)} className={field} />
          <p className="text-xs text-gray-500 mt-1">Each practical is converted to a score out of 20.</p>
          <label className="block text-base font-semibold text-gray-700 mb-1 mt-3" htmlFor="ug-ppass">Practical passing marks (out of 40)</label>
          <input id="ug-ppass" type="number" min={0} max={40} step="0.01" value={ppass} onChange={(e) => setPpass(e.target.value)} placeholder="Default: 20" className={field} />
          <p className="text-xs text-gray-500 mt-1">The two practicals (each converted to 20) are added to 40; the pass is judged on that total, not on each practical. Leave blank for half (20 / 40).</p>
          <label className="block text-base font-semibold text-gray-700 mb-1 mt-3" htmlFor="ug-tmax">Maximum marks of each theory paper</label>
          <input id="ug-tmax" type="number" min={1} step="0.01" value={tmax} onChange={(e) => setTmax(e.target.value)} className={field} />
          <p className="text-xs text-gray-500 mt-1">The 2 theory papers are entered later by the Controller of Examination; each is converted to a score out of 20.</p>
          <label className="block text-base font-semibold text-gray-700 mb-1 mt-3" htmlFor="ug-tpass">Theory pass marks (out of 60)</label>
          <input id="ug-tpass" type="number" min={0} max={60} step="0.01" value={tpass} onChange={(e) => setTpass(e.target.value)} className={field} />
          <p className="text-xs text-gray-500 mt-1">Theory = best two internal tests (20) + theory papers (40) = 60. Theory and practical must each be passed.</p>
        </>)}
        {!su && !isNew && <p className="text-xs text-gray-500 mt-3">The maximum and pass marks of the earlier gradesheet are kept for a repeat.</p>}
        <div className="flex gap-3 mt-5">
          <button onClick={onClose} className="flex-1 py-2.5 border border-gray-200 rounded-xl font-medium hover:bg-gray-50">Cancel</button>
          <button onClick={() => create.mutate()} disabled={create.isPending || !valid} className="flex-1 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-bold hover:bg-[#178F8F] disabled:opacity-60">{create.isPending ? "Creating…" : "Generate"}</button>
        </div>
      </div>
    </div>
  );
}
