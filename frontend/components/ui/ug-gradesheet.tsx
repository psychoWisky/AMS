"use client";
import { useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2, Save } from "lucide-react";
import { api } from "@/services/api";
import { apiErrorMessage, type GradesheetDetail } from "@/components/ui/gradesheet-parts";

// UG gradesheet pieces: a fixed marks grid (3 internal tests, 2 practicals, 2 external theory papers) and the "generate" dialog. The server calculates every
// figure (best-two internal /20, practical /40, theory /60, total /100) and the independent pass flags; there is never a letter grade, grade point or percentage.

const T_CODES = ["it1", "it2", "it3", "pr1", "pr2"];
const COE_CODES = ["th1", "th2"];
const NAMES: Record<string, string> = { it1: "Internal 1", it2: "Internal 2", it3: "Internal 3", pr1: "Practical 1", pr2: "Practical 2", th1: "Theory Paper 1", th2: "Theory Paper 2" };
const cell = "border border-gray-300 px-2 py-2 text-center";
const inp = "w-20 border border-gray-200 rounded-md px-2 py-1 text-center focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:bg-gray-100";
const parseNum = (v: string): number | null => (v.trim() === "" ? null : Number(v));

function Chip({ ok, label }: { ok: boolean | null | undefined; label: string }) {
  if (ok === null || ok === undefined) return <span className="text-gray-400">—</span>;
  return <span className={`inline-flex px-2 py-0.5 rounded-full text-xs font-bold ${ok ? "bg-green-100 text-green-700" : "bg-red-100 text-red-700"}`}>{label}: {ok ? "Pass" : "Fail"}</span>;
}

export function UgMarksGrid({ d, sheetId, onSaved, onDirty }: { d: GradesheetDetail; sheetId: string; onSaved: () => void; onDirty: (v: boolean) => void }) {
  const mk = () => Object.fromEntries(d.entries.map((e) => [e.student_id, Object.fromEntries([...T_CODES, ...COE_CODES].map((c) => [c, e.component_marks[c] == null ? "" : String(e.component_marks[c])]))]));
  const [marks, setMarks] = useState<Record<string, Record<string, string>>>(mk);
  const [dirty, setDirty] = useState(false);
  const [syncedFor, setSyncedFor] = useState(d);
  if (d !== syncedFor) { setSyncedFor(d); setMarks(mk()); setDirty(false); }
  const maxOf = (code: string) => d.structure.components.find((c) => c.code === code)?.max_marks ?? (code.startsWith("it") ? 30 : code.startsWith("th") ? 100 : 20);
  const canTeacher = d.permissions.can_edit_data;
  const canCoe = !!d.permissions.can_enter_theory;
  const set = (sid: string, code: string, v: string) => { setMarks((p) => ({ ...p, [sid]: { ...p[sid], [code]: v } })); setDirty(true); onDirty(true); };

  const save = useMutation({
    // one request, URL and body chosen first: two different api.put calls in a ternary give incompatible AxiosResponse types for useMutation
    mutationFn: () => {
      const url = canCoe ? `/ug/gradesheets/${sheetId}/theory-marks` : `/grading/sheets/${sheetId}/entries`;
      const entries: Record<string, unknown>[] = d.entries.map((e) => canCoe
        ? { student_id: e.student_id, th1: parseNum(marks[e.student_id].th1), th2: parseNum(marks[e.student_id].th2) }
        : { student_id: e.student_id, component_marks: Object.fromEntries(T_CODES.map((c) => [c, parseNum(marks[e.student_id][c])])) });
      return api.put(url, { entries });
    },
    onSuccess: () => { toast.success(canCoe ? "Theory marks saved." : "Gradesheet saved."); setDirty(false); onDirty(false); onSaved(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not save the marks.")),
  });

  const input = (sid: string, code: string, editable: boolean, e: GradesheetDetail["entries"][number]) => (
    <td key={code} className={cell}>
      {editable ? <input type="number" min={0} max={maxOf(code)} step="0.01" value={marks[sid]?.[code] ?? ""} aria-label={`${NAMES[code]} for ${e.student_name ?? "student"}`} onChange={(ev) => set(sid, code, ev.target.value)} className={inp} />
        : e.component_marks[code] == null ? "—" : String(e.component_marks[code])}
    </td>
  );
  return (
    <div data-testid="ug-grid">
      <div className="flex items-center justify-between mb-3">
        <p className="text-sm text-gray-700">Best two of the three internal tests (each ÷3 → /10) count for 20 · each practical → /20 · each theory paper (÷5) → /20. Pass: Theory ≥ 30/60 <b>and</b> Practical ≥ 20/40.</p>
        {(canTeacher || canCoe) && (
          <div className="flex items-center gap-3">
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
              <th className={cell} colSpan={4}>Internal assessment</th><th className={cell} colSpan={3}>Practical</th><th className={cell} colSpan={3}>External theory</th>
              <th className={cell} rowSpan={2}>Theory (60)</th><th className={cell} rowSpan={2}>Total (100)</th><th className={cell} rowSpan={2}>Course result</th>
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
                  {["it1", "it2", "it3"].map((c) => input(e.student_id, c, canTeacher, e))}
                  <td className={`${cell} font-semibold`}>{u?.internal_20 ?? "—"}</td>
                  {["pr1", "pr2"].map((c) => input(e.student_id, c, canTeacher, e))}
                  <td className={cell}><span className="font-semibold">{u?.practical_40 ?? "—"}</span> <Chip ok={u?.practical_pass} label="≥20" /></td>
                  {COE_CODES.map((c) => input(e.student_id, c, canCoe, e))}
                  <td className={`${cell} font-semibold`}>{u?.theory_papers_40 ?? "—"}</td>
                  <td className={cell}><span className="font-semibold">{u?.theory_60 ?? "—"}</span> <Chip ok={u?.theory_pass} label="≥30" /></td>
                  <td className={`${cell} font-semibold`}>{u?.total_100 ?? "—"}</td>
                  <td className={cell}><Chip ok={u?.course_pass} label="Course" /></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

// Generate a UG gradesheet: a fixed structure, so the only choice is the raw maximum of the two practicals (AVFU has not fixed it; 20 = no scaling).
export function UgCreateModal({ offeringId, onClose, onSaved }: { offeringId: string; onClose: () => void; onSaved: (id: string) => void }) {
  const [pmax, setPmax] = useState("20");
  const create = useMutation({
    mutationFn: async () => (await api.post("/grading/sheets", { offering_id: offeringId, gradesheet_type: "new", ug_practical_max: Number(pmax) })).data.id as string,
    onSuccess: (id) => { toast.success("UG gradesheet created."); onSaved(id); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not create the gradesheet.")),
  });
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md p-6">
        <h3 className="text-xl font-bold text-gray-900 mb-1">Generate UG Gradesheet</h3>
        <p className="text-sm text-gray-700 mb-4">Fixed structure: 3 internal tests (30 each), 2 practicals and 2 theory papers (entered later by the Controller of Examination). All enrolled students not yet on a gradesheet are included.</p>
        <label className="block text-base font-semibold text-gray-700 mb-1">Maximum marks of each practical</label>
        <input type="number" min={1} step="0.01" value={pmax} onChange={(e) => setPmax(e.target.value)} className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
        <p className="text-xs text-gray-500 mt-1">Each practical is converted to a score out of 20.</p>
        <div className="flex gap-3 mt-5">
          <button onClick={onClose} className="flex-1 py-2.5 border border-gray-200 rounded-xl font-medium hover:bg-gray-50">Cancel</button>
          <button onClick={() => create.mutate()} disabled={create.isPending || !(Number(pmax) > 0)} className="flex-1 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-bold hover:bg-[#178F8F] disabled:opacity-60">{create.isPending ? "Creating…" : "Generate"}</button>
        </div>
      </div>
    </div>
  );
}
