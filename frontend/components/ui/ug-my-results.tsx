"use client";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/services/api";

// The student's own PUBLISHED UG professional-year results. Renders exactly what GET /ug/results/mine returns: `outcome` / `courses` / `owed` are null when the
// visibility policy hides them (e.g. a result that is not passed), in which case only the published status is shown. Numerical marks and grade points only - never an
// alphabetical grade; P (attendance 60% or below), F and AB are outcome statuses.

interface Course { course_number: string; course_title: string; status: "pass" | "F" | "P" | "AB"; internal_20: string | null; practical_40: string | null; theory_papers_40: string | null; theory_60: string | null; total_100: string | null; percent: string | null; grade_point: string | null; credits: number | null; attempt_no: number; attempt_kind: string; academic_year: string | null }
interface Owed { kind: string; label: string; course_number: string | null }
interface UgResult { id: string; student_name: string; program: string | null; academic_year: string | null; professional_year_label: string; status: string; published_at: string | null; outcome: string | null; progression_allowed: boolean; gpa: string | null; cgpa: string | null; courses: Course[] | null; owed: Owed[] | null }

const OUTCOME: Record<string, [string, string]> = { pass: ["Pass", "text-green-700"], withheld: ["Withheld", "text-red-600"], repeat_year: ["Repeat the professional year", "text-red-600"] };
const STATUS_TEXT: Record<string, string> = { pass: "Pass", F: "F", P: "P (attendance)", AB: "AB (absent, authorised)" };

export function UgMyResults() {
  const { data: rows = [] } = useQuery<UgResult[]>({ queryKey: ["ug-my-results"], queryFn: async () => (await api.get("/ug/results/mine")).data });
  if (rows.length === 0) return null;
  return (
    <div className="mb-6 space-y-4" data-testid="ug-my-results">
      {rows.map((r) => (
        <div key={r.id} className="bg-white rounded-2xl border border-gray-200 p-4">
          <div className="flex flex-wrap justify-between gap-2 mb-2">
            <h2 className="text-lg font-bold text-gray-900">{r.professional_year_label} · {r.academic_year ?? "—"}</h2>
            <span className="text-sm font-semibold">
              {r.outcome ? <span className={OUTCOME[r.outcome]?.[1] ?? "text-gray-700"}>{OUTCOME[r.outcome]?.[0] ?? r.outcome}</span> : <span className="text-gray-700">Published</span>}
            </span>
          </div>
          {(r.gpa || r.cgpa) && (
            <p className="text-sm text-gray-800 mb-2">GPA: <b data-testid="ug-gpa">{r.gpa ?? "—"}</b>{r.cgpa && <> · CGPA: <b data-testid="ug-cgpa">{r.cgpa}</b></>}</p>
          )}
          {r.outcome && r.outcome !== "pass" && <p className="text-sm text-amber-800 mb-2">You cannot progress to the next professional year until this is cleared.</p>}
          {r.owed && r.owed.length > 0 && (
            <ul className="text-sm text-gray-800 mb-2 list-disc ml-5">{r.owed.map((o, i) => <li key={i}>{o.label}{o.course_number ? ` — ${o.course_number}` : ""}</li>)}</ul>
          )}
          {r.courses && (
            <table className="w-full text-sm">
              <thead className="bg-gray-50"><tr>{["Course", "Internal /20", "Practical /40", "Theory papers /40", "Theory /60", "Total /100", "Percent", "Grade point", "Credits", "Result"].map((h) => <th key={h} className="text-left px-3 py-2 font-semibold text-gray-700">{h}</th>)}</tr></thead>
              <tbody>{r.courses.map((c) => (
                <tr key={c.course_number} className="border-t border-gray-100">
                  <td className="px-3 py-2">{c.course_number}<span className="block text-xs text-gray-500">{c.course_title}{c.attempt_no > 1 ? ` · attempt ${c.attempt_no}` : ""}{c.attempt_kind !== "new" ? ` · ${c.attempt_kind === "revised" ? "supplementary" : "make-up"}` : ""}</span></td>
                  <td className="px-3 py-2">{c.internal_20 ?? "—"}</td><td className="px-3 py-2">{c.practical_40 ?? "—"}</td><td className="px-3 py-2">{c.theory_papers_40 ?? "—"}</td>
                  <td className="px-3 py-2">{c.theory_60 ?? "—"}</td><td className="px-3 py-2 font-semibold">{c.total_100 ?? "—"}</td>
                  <td className="px-3 py-2">{c.percent ?? "—"}</td><td className="px-3 py-2 font-semibold">{c.grade_point ?? "—"}</td><td className="px-3 py-2">{c.credits ?? "—"}</td>
                  <td className={`px-3 py-2 font-semibold ${c.status === "pass" ? "text-green-700" : "text-red-600"}`}>{STATUS_TEXT[c.status] ?? c.status}</td>
                </tr>
              ))}</tbody>
            </table>
          )}
        </div>
      ))}
    </div>
  );
}
