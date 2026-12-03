"use client";
import { useMemo, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2 } from "lucide-react";
import { api } from "@/services/api";
import { GRADESHEET_TYPE_LABELS, apiErrorMessage, type ComponentDef, type CourseStudent, type OfferingInfo, type SheetRow } from "@/components/ui/gradesheet-parts";

const THEORY_COMPONENTS = [
  { code: "first_test", label: "First Test" },
  { code: "mid_term", label: "Mid Term" },
  { code: "end_term", label: "End Term" },
];

interface Props {
  mode: "create" | "edit";
  offering: Pick<OfferingInfo, "id" | "course_number" | "credit"> & { credit_type?: string };
  students?: CourseStudent[];
  sheets?: SheetRow[];
  sheetId?: string;
  initial?: { total_theory_marks: number; theory_pass_marks: number; total_practical_marks: number; practical_pass_marks: number; components: ComponentDef[] };
  onClose: () => void;
  onSaved: (sheetId: string) => void;
}

const cents = (v: string) => Math.round((Number(v) || 0) * 100);

// Generate Gradesheet (create) / Edit structure (edit). Course number and credit come from the
// selected offering (never typed by the user); the backend re-validates every rule below.
export function GradesheetStructureModal({ mode, offering, students = [], sheets = [], sheetId, initial, onClose, onSaved }: Props) {
  const initComp = (code: string) => initial?.components.find((c) => c.code === code);
  const [type, setType] = useState("new");
  const [relatedId, setRelatedId] = useState("");
  const [theoryTotal, setTheoryTotal] = useState(initial ? String(initial.total_theory_marks || "") : "");
  const [theoryPass, setTheoryPass] = useState(initial ? String(initial.theory_pass_marks || "") : "");
  const [picked, setPicked] = useState<Record<string, { on: boolean; max: string }>>(
    Object.fromEntries(THEORY_COMPONENTS.map((c) => [c.code, { on: !!initComp(c.code), max: initComp(c.code) ? String(initComp(c.code)!.max_marks) : "" }])),
  );
  const [practicalTotal, setPracticalTotal] = useState(initial ? String(initial.total_practical_marks || "") : "");
  const [practicalPass, setPracticalPass] = useState(initial ? String(initial.practical_pass_marks || "") : "");
  // A New gradesheet can only take students who are not yet on another New gradesheet of this course (the backend decides and enforces this); the initial type
  // is New, so the selection starts with every remaining student. The other types may include any registered student.
  const remainingIds = students.filter((s) => !s.covered_by_new).map((s) => s.id);
  const [subset, setSubset] = useState<Set<string>>(new Set(remainingIds));
  const isNew = type === "new";
  // AZ — Make up: authorised-absent (AB) / US students; Repeat: failed (F) / unauthorised-absent / I students; the backend enforces both.
  const lockedFor = (s: CourseStudent) => (type === "new" ? !!s.covered_by_new : type === "make_up" ? !s.makeup_eligible : type === "repeat" ? !s.repeat_eligible : false);
  const eligibleIds = students.filter((s) => !lockedFor(s)).map((s) => s.id);
  const noneRemaining = mode === "create" && students.length > 0 && eligibleIds.length === 0;
  const pickType = (k: string) => {
    setType(k);
    setSubset(new Set(students.filter((s) => (k === "new" ? !s.covered_by_new : k === "make_up" ? s.makeup_eligible : k === "repeat" ? s.repeat_eligible : true)).map((s) => s.id)));
  };

  const selectedSum = useMemo(() => THEORY_COMPONENTS.reduce((n, c) => n + (picked[c.code].on ? cents(picked[c.code].max) : 0), 0), [picked]);
  const anySelected = THEORY_COMPONENTS.some((c) => picked[c.code].on);
  const theoryOk = cents(theoryTotal) === 0 ? !anySelected : anySelected && selectedSum === cents(theoryTotal);
  const marksOk = cents(theoryTotal) > 0 || cents(practicalTotal) > 0;
  const passOk = cents(theoryPass) <= cents(theoryTotal) && cents(practicalPass) <= cents(practicalTotal);
  const subsetOk = mode === "edit" || students.length === 0 || (subset.size > 0 && !noneRemaining);
  // BUSINESS_LOGIC.md AX.3 — a non-credit course is graded S / US / I with no marks structure
  const nonCredit = offering.credit_type === "Non-credit";
  const valid = nonCredit ? subsetOk : theoryOk && marksOk && passOk && subsetOk;

  const save = useMutation({
    mutationFn: async () => {
      const structure = {
        total_theory_marks: Number(theoryTotal) || 0, theory_pass_marks: Number(theoryPass) || 0,
        theory_components: THEORY_COMPONENTS.filter((c) => picked[c.code].on).map((c) => ({ code: c.code, max_marks: Number(picked[c.code].max) || 0 })),
        total_practical_marks: Number(practicalTotal) || 0, practical_pass_marks: Number(practicalPass) || 0,
      };
      if (mode === "edit") {
        await api.put(`/grading/sheets/${sheetId}/structure`, structure);
        return sheetId!;
      }
      const res = await api.post("/grading/sheets", {
        offering_id: offering.id, gradesheet_type: type, ...structure,
        ...(type !== "new" && relatedId ? { related_sheet_id: relatedId } : {}),
        // New: always the explicit list (the backend's default for an omitted list is "every remaining student"). Other types: as before, omitted when everyone is included.
        ...(students.length > 0 && (type !== "revised" || subset.size < students.length) ? { student_ids: [...subset] } : {}),
      });
      return res.data.id as string;
    },
    onSuccess: (id) => { toast.success(mode === "edit" ? "Gradesheet structure updated." : "Gradesheet created."); onSaved(id); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not save the gradesheet.")),
  });

  const input = "w-full border border-gray-200 rounded-lg px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]";

  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-2xl max-h-[92vh] overflow-y-auto">
        <div className="px-6 py-4 border-b border-gray-100">
          <h3 className="text-xl font-bold text-gray-900">{mode === "create" ? "Generate Gradesheet" : "Edit Gradesheet Structure"}</h3>
        </div>
        <div className="px-6 py-5 space-y-5">
          <div className="grid grid-cols-2 gap-4">
            <div><label className="block text-sm font-semibold text-gray-700 mb-1">Course Number</label><input readOnly value={offering.course_number} className={`${input} bg-gray-50`} /></div>
            <div><label className="block text-sm font-semibold text-gray-700 mb-1">Credit Hours</label><input readOnly value={offering.credit} className={`${input} bg-gray-50`} /></div>
          </div>

          {mode === "create" && (
            <div>
              <label className="block text-sm font-semibold text-gray-700 mb-1">Gradesheet Type</label>
              <div className="flex flex-wrap gap-4">
                {Object.entries(GRADESHEET_TYPE_LABELS).filter(([k]) => k !== "revised").map(([k, label]) => (   // a reverted sheet is corrected in place (AZ), so no "Revised" sheet is offered
                  <label key={k} className="flex items-center gap-2 text-base"><input type="radio" name="gs-type" checked={type === k} onChange={() => pickType(k)} />{label} Gradesheet</label>
                ))}
              </div>
              <div className="mt-3 space-y-3">
                {!isNew && (
                  <div>
                    <label className="block text-sm font-semibold text-gray-700 mb-1">Related gradesheet (optional)</label>
                    <select value={relatedId} onChange={(e) => setRelatedId(e.target.value)} className={input}>
                      <option value="">— none —</option>
                      {sheets.map((s) => <option key={s.id} value={s.id}>{GRADESHEET_TYPE_LABELS[s.gradesheet_type] ?? s.gradesheet_type} · {s.teacher ?? "—"} · {s.status}</option>)}
                    </select>
                  </div>
                )}
                {students.length > 0 && (
                  <div data-testid="student-picker">
                    <div className="flex flex-wrap items-center justify-between gap-2 mb-1">
                      <p className="text-sm font-semibold text-gray-700" data-testid="student-counts">
                        Students included — selected {subset.size} of {eligibleIds.length}{isNew ? ` available · ${students.length - remainingIds.length} already on a New gradesheet · ${remainingIds.length} remaining` : ` eligible`}
                      </p>
                      <div className="flex gap-3 text-sm font-semibold">
                        <button type="button" onClick={() => setSubset(new Set(eligibleIds))} disabled={eligibleIds.length === 0 || subset.size === eligibleIds.length} className="text-[#0D6E6E] hover:underline disabled:opacity-40 disabled:no-underline">Select All</button>
                        <button type="button" onClick={() => setSubset(new Set())} disabled={subset.size === 0} className="text-[#0D6E6E] hover:underline disabled:opacity-40 disabled:no-underline">Deselect All</button>
                      </div>
                    </div>
                    <div className="max-h-60 overflow-y-auto border border-gray-200 rounded-lg p-2 space-y-1">
                      {students.map((s) => {
                        const locked = lockedFor(s);
                        return (
                          <label key={s.id} data-student-id={s.id} className={`flex items-center gap-2 text-sm ${locked ? "text-gray-400" : ""}`}>
                            <input type="checkbox" disabled={locked} checked={!locked && subset.has(s.id)}
                              onChange={(e) => setSubset((prev) => { const n = new Set(prev); if (e.target.checked) n.add(s.id); else n.delete(s.id); return n; })} />
                            <span className="font-mono">{s.roll_no ?? "—"}</span> {s.name}
                            {locked && <span className="ml-auto text-xs rounded-full bg-gray-100 text-gray-600 px-2 py-0.5">{isNew ? `Already on a New gradesheet${s.new_sheet_status ? ` (${s.new_sheet_status.replace(/_/g, " ")})` : ""}` : "Not eligible"}</span>}
                          </label>
                        );
                      })}
                    </div>
                    {noneRemaining
                      ? <p className="text-sm text-red-600 mt-1">{isNew ? "Every registered student already has a New gradesheet. Choose Repeat or Make up." : "No student of this course is eligible for this gradesheet type."}</p>
                      : subset.size === 0 && <p className="text-sm text-red-600 mt-1">Select at least one student.</p>}
                  </div>
                )}
              </div>
            </div>
          )}

          {nonCredit ? (
            <p className="rounded-xl border border-sky-200 bg-sky-50 px-4 py-3 text-sm text-sky-900">
              Non-credit course: no marks structure. You will grade each student <b>S</b> (Satisfactory), <b>US</b> (Unsatisfactory) or <b>I</b> (Incomplete). These grades are not counted in the GPA.
            </p>
          ) : (<>
          <div className="border border-gray-200 rounded-xl p-4 space-y-3">
            <h4 className="font-bold text-gray-900">Theory</h4>
            <div className="grid grid-cols-2 gap-4">
              <div><label className="block text-sm font-semibold text-gray-700 mb-1">Total Theory Marks</label><input type="number" min={0} step="0.01" value={theoryTotal} onChange={(e) => setTheoryTotal(e.target.value)} className={input} /></div>
              <div><label className="block text-sm font-semibold text-gray-700 mb-1">Theory Pass Marks</label><input type="number" min={0} step="0.01" value={theoryPass} onChange={(e) => setTheoryPass(e.target.value)} className={input} /></div>
            </div>
            <div className="space-y-2">
              <p className="text-sm font-semibold text-gray-700">Assessment Components</p>
              {THEORY_COMPONENTS.map((c) => (
                <div key={c.code} className="flex items-center gap-3">
                  <label className="flex items-center gap-2 w-40 text-base">
                    <input type="checkbox" checked={picked[c.code].on} onChange={(e) => setPicked((p) => ({ ...p, [c.code]: { ...p[c.code], on: e.target.checked } }))} />{c.label}
                  </label>
                  {picked[c.code].on && (
                    <input type="number" min={0} step="0.01" placeholder="Enter Total Marks" value={picked[c.code].max}
                      onChange={(e) => setPicked((p) => ({ ...p, [c.code]: { ...p[c.code], max: e.target.value } }))} className={`${input} max-w-[12rem]`} />
                  )}
                </div>
              ))}
              {(anySelected || cents(theoryTotal) > 0) && (
                <p className={`text-sm font-semibold ${theoryOk ? "text-green-700" : "text-red-600"}`}>
                  Selected components total {selectedSum / 100} of {cents(theoryTotal) / 100} Total Theory Marks{theoryOk ? " ✓" : " — they must be equal."}
                </p>
              )}
            </div>
          </div>

          <div className="border border-gray-200 rounded-xl p-4 space-y-3">
            <h4 className="font-bold text-gray-900">Practical</h4>
            <div className="grid grid-cols-2 gap-4">
              <div><label className="block text-sm font-semibold text-gray-700 mb-1">Total Practical Marks</label><input type="number" min={0} step="0.01" value={practicalTotal} onChange={(e) => setPracticalTotal(e.target.value)} className={input} /></div>
              <div><label className="block text-sm font-semibold text-gray-700 mb-1">Practical Pass Marks</label><input type="number" min={0} step="0.01" value={practicalPass} onChange={(e) => setPracticalPass(e.target.value)} className={input} /></div>
            </div>
          </div>
          {!marksOk && <p className="text-sm text-red-600">Configure Total Theory Marks and/or Total Practical Marks.</p>}
          {!passOk && <p className="text-sm text-red-600">Pass marks cannot exceed the corresponding total.</p>}
          </>)}
        </div>
        <div className="flex justify-end gap-3 px-6 py-4 border-t border-gray-100">
          <button onClick={onClose} disabled={save.isPending} className="px-5 py-2.5 border border-gray-200 rounded-xl font-semibold text-gray-700 hover:bg-gray-50">Close</button>
          <button onClick={() => save.mutate()} disabled={!valid || save.isPending}
            className="px-5 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-semibold hover:bg-[#0a5858] disabled:opacity-50 inline-flex items-center gap-2">
            {save.isPending && <Loader2 size={16} className="animate-spin" />}Save Changes
          </button>
        </div>
      </div>
    </div>
  );
}
