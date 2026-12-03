"use client";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Eye, GraduationCap, Loader2, Search } from "lucide-react";
import { api } from "@/services/api";
import { ResultDetailModal, ResultStatusBadge, type ResultListRow } from "@/components/ui/result-parts";

// BUSINESS_LOGIC.md AZ — Student Results for staff: search a student (Major Advisor: own students, HOD: department,
// I/C: scope, DPGS / CoE: all), see their semester results (GPA/CGPA, or WH while a course is outstanding), open the
// marksheet and the Grade Card PDF. The server decides who may see what.
interface Student { id: string; name: string; roll_no: string | null; programme: string | null; department: string | null }

export default function StudentResultsPage() {
  const [q, setQ] = useState("");
  const [term, setTerm] = useState("");
  const [student, setStudent] = useState<Student | null>(null);
  const [openId, setOpenId] = useState<string | null>(null);

  const { data: found = [], isFetching } = useQuery<Student[]>({
    queryKey: ["sr-search", term],
    queryFn: async () => (await api.get("/results/students", { params: { q: term || undefined } })).data,
  });
  const { data: rows = [], isLoading: loadingResults, isError } = useQuery<ResultListRow[]>({
    queryKey: ["sr-results", student?.id],
    queryFn: async () => (await api.get(`/results/student/${student!.id}`)).data,
    enabled: !!student,
  });
  const th = "text-left px-4 py-3 font-semibold text-gray-700";

  return (
    <div className="p-6 w-full">
      <div className="mb-6">
        <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><GraduationCap size={24} className="text-[#0D6E6E]" />Student Results</h1>
        <p className="text-gray-700 text-base mt-1">Search a student to see their semester results, GPA / CGPA and grade card</p>
      </div>

      {!student ? (
        <div className="bg-white rounded-2xl border border-gray-200 p-4">
          <form onSubmit={(e) => { e.preventDefault(); setTerm(q.trim()); }} className="flex gap-2 mb-4">
            <div className="relative flex-1 max-w-md">
              <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
              <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Roll number or name" className="w-full border border-gray-200 rounded-xl pl-9 pr-3 py-2.5 focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
            </div>
            <button className="px-5 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-semibold hover:bg-[#0a5858]">Search</button>
          </form>
          {isFetching ? <div className="flex items-center justify-center py-10 text-gray-600"><Loader2 className="animate-spin mr-2" />Searching…</div>
            : found.length === 0 ? <p className="text-center py-10 text-gray-600">No students found.</p>
            : (
              <table className="w-full text-sm">
                <thead className="bg-gray-50 border-b border-gray-200"><tr>{["Roll No", "Name", "Programme", "Department", "Action"].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
                <tbody>
                  {found.map((s, i) => (
                    <tr key={s.id} className={i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                      <td className="px-4 py-3 font-mono">{s.roll_no ?? "—"}</td><td className="px-4 py-3">{s.name}</td>
                      <td className="px-4 py-3">{s.programme ?? "—"}</td><td className="px-4 py-3">{s.department ?? "—"}</td>
                      <td className="px-4 py-3"><button onClick={() => setStudent(s)} className="flex items-center gap-1.5 px-3 py-1.5 text-sm font-semibold text-[#0D6E6E] border border-[#0D6E6E] rounded-lg hover:bg-[#E6F4F4]"><Eye size={13} /> View Results</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
        </div>
      ) : (
        <div className="bg-white rounded-2xl border border-gray-200 p-4">
          <div className="flex items-center justify-between mb-4">
            <p className="font-semibold text-gray-900"><span className="font-mono">{student.roll_no ?? "—"}</span> · {student.name} <span className="text-gray-600 font-normal">· {student.programme ?? "—"}</span></p>
            <button onClick={() => setStudent(null)} className="px-4 py-2 border border-gray-200 rounded-xl font-semibold text-gray-700 hover:bg-gray-50">Back to search</button>
          </div>
          {loadingResults ? <div className="flex items-center justify-center py-10 text-gray-600"><Loader2 className="animate-spin mr-2" />Loading…</div>
            : isError ? <p className="text-center py-10 text-red-600">Could not load the results.</p>
            : rows.length === 0 ? <p className="text-center py-10 text-gray-600">No published results for this student yet.</p>
            : (
              <table className="w-full text-sm">
                <thead className="bg-gray-50 border-b border-gray-200"><tr>{["SL No", "Semester", "Academic Year", "Result", "GPA", "Action"].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
                <tbody>
                  {rows.map((r, i) => (
                    <tr key={r.id} className={i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                      <td className="px-4 py-3 text-gray-600">{i + 1}</td><td className="px-4 py-3">{r.semester ?? "—"}</td><td className="px-4 py-3">{r.academic_year ?? "—"}</td>
                      <td className="px-4 py-3"><ResultStatusBadge status={r.result_status} label={r.result_status_label} /></td>
                      <td className="px-4 py-3 font-semibold">{r.gpa ?? "—"}</td>
                      <td className="px-4 py-3"><button onClick={() => setOpenId(r.id)} className="flex items-center gap-1.5 px-3 py-1.5 text-sm font-semibold text-[#0D6E6E] border border-[#0D6E6E] rounded-lg hover:bg-[#E6F4F4]"><Eye size={13} /> View Details</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
        </div>
      )}
      {openId && <ResultDetailModal resultId={openId} onClose={() => setOpenId(null)} />}
    </div>
  );
}
