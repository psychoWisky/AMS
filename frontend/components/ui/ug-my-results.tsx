"use client";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/services/api";

// The student's own PUBLISHED UG professional-year results. Renders exactly what GET /ug/results/mine returns: `outcome` / `courses` are null when the
// visibility policy hides them (e.g. a withheld result), in which case only the published status is shown.

interface Course { course_number: string; course_title: string; internal_20: string | null; practical_40: string | null; theory_papers_40: string | null; theory_60: string | null; total_100: string | null; practical_pass: boolean; theory_pass: boolean; course_pass: boolean }
interface UgResult { id: string; student_name: string; program: string | null; academic_year: string | null; professional_year_label: string; status: string; published_at: string | null; outcome: string | null; courses: Course[] | null }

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
              {r.outcome ? <span className={r.outcome === "withheld" ? "text-red-600" : "text-green-700"}>{r.outcome === "withheld" ? "Withheld" : "Pass"}</span> : <span className="text-gray-700">Published</span>}
            </span>
          </div>
          {r.courses && (
            <table className="w-full text-sm">
              <thead className="bg-gray-50"><tr>{["Course", "Internal /20", "Practical /40", "Theory papers /40", "Theory /60", "Total /100", "Result"].map((h) => <th key={h} className="text-left px-3 py-2 font-semibold text-gray-700">{h}</th>)}</tr></thead>
              <tbody>{r.courses.map((c) => (
                <tr key={c.course_number} className="border-t border-gray-100">
                  <td className="px-3 py-2">{c.course_number}<span className="block text-xs text-gray-500">{c.course_title}</span></td>
                  <td className="px-3 py-2">{c.internal_20 ?? "—"}</td><td className="px-3 py-2">{c.practical_40 ?? "—"}</td><td className="px-3 py-2">{c.theory_papers_40 ?? "—"}</td>
                  <td className="px-3 py-2">{c.theory_60 ?? "—"}</td><td className="px-3 py-2 font-semibold">{c.total_100 ?? "—"}</td>
                  <td className={`px-3 py-2 font-semibold ${c.course_pass ? "text-green-700" : "text-red-600"}`}>{c.course_pass ? "Pass" : "Fail"}</td>
                </tr>
              ))}</tbody>
            </table>
          )}
        </div>
      ))}
    </div>
  );
}
