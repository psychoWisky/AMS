"use client";
import { useQuery } from "@tanstack/react-query";
import { Loader2, X } from "lucide-react";
import { api } from "@/services/api";

// A UG student's CURRENT professional-year state (staff view): what is still owed (P course repeat, supplementary / Revised, Make-up, whole-year repeat), whether the student may
// progress, and every attempt (original, supplementary, make-up, repeat) - history is never overwritten; the latest approved result of a course is marked as current.

interface Progress {
  professional_year: number | null; professional_year_label?: string; outcome: string; progression_allowed: boolean; f_count?: number; f_limit?: number;
  owed: { kind: string; label: string; course_number: string | null; reason: string }[];
  history: { course_number: string; academic_year: string | null; gradesheet_type: string; status: string; percent: string | null; grade_point: string | null; current: boolean }[];
}
const TYPE: Record<string, string> = { new: "New", revised: "Revised (supplementary)", make_up: "Make-up" };
const OUTCOME: Record<string, string> = { none: "Nothing finalised yet", pass: "Cleared", withheld: "Withheld — something is still owed", repeat_year: "The whole professional year must be repeated" };

export function UgProgressModal({ studentId, name, onClose }: { studentId: string; name: string; onClose: () => void }) {
  const { data, isLoading, isError } = useQuery<Progress>({ queryKey: ["ug-progress", studentId], queryFn: async () => (await api.get(`/ug/students/${studentId}/progress`)).data });
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4" role="dialog">
      <div className="bg-white rounded-2xl w-full max-w-3xl max-h-[90vh] overflow-auto p-6">
        <div className="flex justify-between items-start mb-3">
          <h2 className="text-xl font-bold text-gray-900">Academic progress — {name}</h2>
          <button onClick={onClose} aria-label="Close"><X size={20} /></button>
        </div>
        {isLoading ? <div className="py-8 text-center text-gray-600"><Loader2 className="animate-spin inline mr-2" />Loading…</div> : isError || !data ? <p className="text-red-600">Could not load the progress.</p> : (
          <>
            <p className="text-gray-800">{data.professional_year_label ?? "No professional year assigned"} · <b>{OUTCOME[data.outcome] ?? data.outcome}</b>{data.f_limit != null && <> · F courses {data.f_count} (limit {data.f_limit})</>}</p>
            <p className={`mt-1 mb-3 text-sm font-semibold ${data.progression_allowed ? "text-green-700" : "text-red-600"}`}>{data.progression_allowed ? "May progress to the next professional year." : "Cannot progress until everything owed is cleared."}</p>
            {data.owed.length > 0 && <ul className="list-disc ml-5 mb-3 text-sm text-gray-800">{data.owed.map((o, i) => <li key={i}>{o.label}{o.course_number ? ` — ${o.course_number}` : ""} <span className="text-gray-500">({o.reason})</span></li>)}</ul>}
            <table className="w-full text-sm border border-gray-200">
              <thead className="bg-gray-50"><tr>{["Course", "Academic year", "Gradesheet", "Status", "Percent", "Grade point", ""].map((h) => <th key={h} className="px-3 py-2 text-left font-semibold text-gray-700">{h}</th>)}</tr></thead>
              <tbody>{data.history.map((h, i) => (
                <tr key={i} className="border-t border-gray-100"><td className="px-3 py-2">{h.course_number}</td><td className="px-3 py-2">{h.academic_year ?? "—"}</td><td className="px-3 py-2">{TYPE[h.gradesheet_type] ?? h.gradesheet_type}</td>
                  <td className="px-3 py-2 font-semibold">{h.status === "pass" ? "Pass" : h.status}</td><td className="px-3 py-2">{h.percent ?? "—"}</td><td className="px-3 py-2">{h.grade_point ?? "—"}</td><td className="px-3 py-2 text-xs text-gray-500">{h.current ? "current" : "earlier attempt"}</td></tr>
              ))}</tbody>
            </table>
          </>
        )}
      </div>
    </div>
  );
}
