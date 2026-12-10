"use client";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/services/api";

// The student's own PUBLISHED UG professional-year results. Renders exactly what GET /ug/results/mine returns: `outcome` / `courses` / `owed` are null when the
// visibility policy hides them (e.g. a result that is not passed), in which case only the published status is shown. Numerical marks and grade points only - never an
// alphabetical grade; P (attendance 60% or below), F and AB are outcome statuses.

interface Course { course_number: string; course_title: string; status: "pass" | "F" | "P" | "AB" | "S" | "US"; non_credit?: boolean; ncc?: boolean; grace_theory?: string | null; grace_practical?: string | null; internal_20: string | null; practical_40: string | null; theory_papers_40: string | null; theory_60: string | null; total_100: string | null; percent: string | null; grade_point: string | null; credits: number | null; attempt_no: number; attempt_kind: string; academic_year: string | null }
interface Owed { kind: string; label: string; course_number: string | null }
interface UgResult { id: string; student_name: string; program: string | null; academic_year: string | null; professional_year_label: string; status: string; published_at: string | null; outcome: string | null; progression_allowed: boolean; gpa: string | null; cgpa: string | null; courses: Course[] | null; owed: Owed[] | null }

const OUTCOME: Record<string, [string, string]> = { pass: ["Pass", "text-green-700"], withheld: ["Withheld", "text-red-600"], repeat_year: ["Repeat the professional year", "text-red-600"] };
const STATUS_TEXT: Record<string, string> = { pass: "Pass", F: "F", P: "P (attendance)", AB: "AB (absent, authorised)", S: "Satisfactory", US: "Unsatisfactory" };
const PASSED = new Set(["pass", "S"]);
const Grace = ({ v }: { v?: string | null }) => (v && Number(v) > 0 ? <span className="block text-xs font-semibold text-indigo-700">+{v} (moderation)</span> : null);

// The final consolidated result (published professional-year results + the internship outcome), from GET /ug/internship/mine (empty when nothing is published or the
// internship module is off). "internship_unresolved" is never shown as complete or failed: AVFU has yet to decide.
interface FinalResult {
  id: string; internship_status: "completed" | "repeat_internship" | "internship_unresolved"; label: string; cgpa: string | null; published_at: string | null;
  years?: { professional_year: number; label: string; academic_year: string | null; outcome: string; gpa: string | null }[];
  internship?: { attempt_no: number; result: string | null; status: string; label: string };
}
const FINAL_TEXT: Record<string, [string, string]> = {
  completed: ["Internship completed (Satisfactory)", "text-green-700"],
  repeat_internship: ["Unsatisfactory — one additional internship year", "text-amber-700"],
  internship_unresolved: ["Unsatisfactory in the additional internship year — pending AVFU decision", "text-amber-700"],
};
const YEAR_OUTCOME: Record<string, string> = { pass: "Pass", withheld: "Withheld", repeat_year: "Repeat the professional year" };

function UgFinalResults() {
  const { data: finals = [] } = useQuery<FinalResult[]>({ queryKey: ["ug-final-mine"], queryFn: async () => (await api.get("/ug/internship/mine")).data });
  if (finals.length === 0) return null;
  return (
    <div className="mb-6 space-y-4">{finals.map((f) => {
      const [text, colour] = FINAL_TEXT[f.internship_status] ?? [f.label, "text-gray-700"];
      return (
        <div key={f.id} className="bg-white rounded-2xl border-2 border-[#0D6E6E] p-4" data-testid="ug-final-result">
          <div className="flex flex-wrap justify-between gap-2 mb-2">
            <h2 className="text-lg font-bold text-gray-900">Final result</h2>
            <span className={`text-sm font-semibold ${colour}`}>{text}</span>
          </div>
          {f.cgpa && <p className="text-sm text-gray-800 mb-2">CGPA: <b>{f.cgpa}</b> <span className="text-gray-500">(the internship is not part of the CGPA)</span></p>}
          {f.internship && <p className="text-sm text-gray-800 mb-2">Internship attempt {f.internship.attempt_no}: <b>{f.internship.result === "S" ? "Satisfactory" : f.internship.result === "US" ? "Unsatisfactory" : "—"}</b></p>}
          {f.years && f.years.length > 0 && (
            <table className="w-full text-sm">
              <thead className="bg-gray-50"><tr>{["Professional year", "Academic year", "Outcome", "GPA"].map((h) => <th key={h} className="text-left px-3 py-2 font-semibold text-gray-700">{h}</th>)}</tr></thead>
              <tbody>{f.years.map((y) => (
                <tr key={y.professional_year} className="border-t border-gray-100"><td className="px-3 py-2">{y.label}</td><td className="px-3 py-2">{y.academic_year ?? "—"}</td><td className="px-3 py-2">{YEAR_OUTCOME[y.outcome] ?? y.outcome}</td><td className="px-3 py-2 font-semibold">{y.gpa ?? "—"}</td></tr>
              ))}</tbody>
            </table>
          )}
          {f.published_at && <p className="text-xs text-gray-500 mt-2">Published {new Date(f.published_at).toLocaleDateString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric" })}</p>}
        </div>
      );
    })}</div>
  );
}

export function UgMyResults() {
  const { data: rows = [] } = useQuery<UgResult[]>({ queryKey: ["ug-my-results"], queryFn: async () => (await api.get("/ug/results/mine")).data });
  if (rows.length === 0) return <UgFinalResults />;
  return (
    <div className="mb-6 space-y-4" data-testid="ug-my-results">
      <UgFinalResults />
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
            <ul className="text-sm text-gray-800 mb-2 list-disc ml-5">{r.owed.map((o, i) => <li key={i}>{o.label}{o.course_number ? ` — ${o.course_number}` : ""}{o.kind === "ncc_outstanding" && <span className="text-gray-500"> (NCC — must be cleared before the internship)</span>}</li>)}</ul>
          )}
          {r.courses && (
            <table className="w-full text-sm">
              <thead className="bg-gray-50"><tr>{["Course", "Internal /20", "Practical /40", "Theory papers /40", "Theory /60", "Total /100", "Percent", "Grade point", "Credits", "Result"].map((h) => <th key={h} className="text-left px-3 py-2 font-semibold text-gray-700">{h}</th>)}</tr></thead>
              <tbody>{r.courses.map((c) => {
                const nonCredit = c.non_credit || c.status === "S" || c.status === "US";
                return (
                  <tr key={c.course_number} className="border-t border-gray-100">
                    <td className="px-3 py-2">{c.course_number}{c.ncc && <span className="ml-1 px-1.5 py-0.5 bg-amber-50 text-amber-800 rounded text-[10px] font-bold">NCC</span>}<span className="block text-xs text-gray-500">{c.course_title}{c.attempt_no > 1 ? ` · attempt ${c.attempt_no}` : ""}{c.attempt_kind !== "new" ? ` · ${c.attempt_kind === "revised" ? "supplementary" : "make-up"}` : ""}</span></td>
                    {nonCredit ? <td className="px-3 py-2 text-gray-500 italic" colSpan={8}>Non-credit course — no marks or grade point (not counted in the GPA)</td> : <>
                      <td className="px-3 py-2">{c.internal_20 ?? "—"}</td><td className="px-3 py-2">{c.practical_40 ?? "—"}<Grace v={c.grace_practical} /></td><td className="px-3 py-2">{c.theory_papers_40 ?? "—"}</td>
                      <td className="px-3 py-2">{c.theory_60 ?? "—"}<Grace v={c.grace_theory} /></td><td className="px-3 py-2 font-semibold">{c.total_100 ?? "—"}</td>
                      <td className="px-3 py-2">{c.percent ?? "—"}</td><td className="px-3 py-2 font-semibold">{c.grade_point ?? "—"}</td><td className="px-3 py-2">{c.credits ?? "—"}</td>
                    </>}
                    <td className={`px-3 py-2 font-semibold ${PASSED.has(c.status) ? "text-green-700" : "text-red-600"}`}>{STATUS_TEXT[c.status] ?? c.status}</td>
                  </tr>
                );
              })}</tbody>
            </table>
          )}
        </div>
      ))}
    </div>
  );
}
