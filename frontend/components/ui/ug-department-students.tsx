"use client";
import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { GraduationCap, Loader2, Search } from "lucide-react";
import { api } from "@/services/api";
import { UG_YEAR_LABELS } from "@/lib/ug";

// HOD: the UG students enrolled in the UG offerings OWNED by the HOD's department (GET /ug/department/students). UG students belong to a college, not to a department,
// so they no longer appear in the department's normal student list; this separate section lists them per course. Super Admin sees every department's.

interface Row {
  student_id: string; name: string; roll: string | null; program: string | null; college: string | null; current_professional_year: number | null;
  offering_id: string; course_number: string; course_title: string; offering_professional_year: number | null; professional_year_label: string | null;
}

const errText = (e: unknown) => (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "Could not load the UG students.";

export function UgDepartmentStudents() {
  const [offeringId, setOfferingId] = useState("");
  const [search, setSearch] = useState("");
  const { data: rows = [], isLoading, isError, error } = useQuery<Row[]>({
    queryKey: ["ug-department-students"],
    queryFn: async () => (await api.get("/ug/department/students")).data,
  });
  const offerings = useMemo(() => {
    const m = new Map<string, string>();
    rows.forEach((r) => { if (!m.has(r.offering_id)) m.set(r.offering_id, `${r.course_number} — ${r.course_title}${r.professional_year_label ? ` (${r.professional_year_label})` : ""}`); });
    return [...m.entries()];
  }, [rows]);
  const shown = useMemo(() => {
    const q = search.trim().toLowerCase();
    return rows.filter((r) => (!offeringId || r.offering_id === offeringId) && (!q || [r.name, r.roll, r.college, r.program].some((v) => (v ?? "").toLowerCase().includes(q))));
  }, [rows, offeringId, search]);
  const th = "text-left px-3 py-3 font-semibold text-gray-700 whitespace-nowrap";

  return (
    <section data-testid="ug-department-students">
      <p className="text-sm text-gray-700 mb-3">UG students belong to a college, not to a department. Listed here are the UG students enrolled in the UG courses offered by your department.</p>
      <div className="flex flex-wrap items-center gap-3 mb-4">
        <select value={offeringId} onChange={(e) => setOfferingId(e.target.value)} aria-label="UG course"
          className="border border-gray-200 rounded-xl px-3 py-2.5 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] bg-white max-w-md">
          <option value="">All UG courses</option>
          {offerings.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select>
        <div className="relative">
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
          <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Name, roll no., college…" aria-label="Search UG students"
            className="pl-9 pr-3 py-2.5 border border-gray-200 rounded-xl text-base w-72 focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
        </div>
      </div>
      <div className="bg-white rounded-2xl border border-gray-200 overflow-auto max-h-[65vh]">
        {isLoading ? <div className="flex justify-center py-16"><Loader2 className="animate-spin text-gray-600" /></div>
          : isError ? <div className="text-center py-16 text-red-600">{errText(error)}</div>
          : shown.length === 0 ? <div className="text-center py-16 text-gray-600"><GraduationCap size={40} className="mx-auto mb-3 opacity-30" /><p>No UG students found.</p></div>
          : (
            <table className="w-full text-sm">
              <thead className="bg-gray-50 border-b border-gray-200 sticky top-0 z-10">
                <tr>{["SL No", "Course", "Course year", "Roll No", "Name", "College", "Programme", "Student's current year"].map((h) => <th key={h} className={th}>{h}</th>)}</tr>
              </thead>
              <tbody>
                {shown.map((r, i) => (
                  <tr key={`${r.offering_id}-${r.student_id}`} className={i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                    <td className="px-3 py-3 text-gray-600">{i + 1}</td>
                    <td className="px-3 py-3">{r.course_number}<span className="block text-xs text-gray-500">{r.course_title}</span></td>
                    <td className="px-3 py-3 text-gray-700">{r.professional_year_label ?? "—"}</td>
                    <td className="px-3 py-3 font-mono text-[#0D6E6E] whitespace-nowrap">{r.roll ?? "—"}</td>
                    <td className="px-3 py-3 font-medium">{r.name}</td>
                    <td className="px-3 py-3 text-gray-700">{r.college ?? "—"}</td>
                    <td className="px-3 py-3 text-gray-700">{r.program ?? "—"}</td>
                    <td className="px-3 py-3 text-gray-700">{r.current_professional_year ? UG_YEAR_LABELS[r.current_professional_year] : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
      </div>
      <p className="text-sm text-gray-600 mt-2">{shown.length} row{shown.length === 1 ? "" : "s"}</p>
    </section>
  );
}
