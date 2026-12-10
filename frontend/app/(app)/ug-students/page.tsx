"use client";
import { useMemo, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { GraduationCap, Loader2, Search } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/services/api";
import { UG_YEAR_LABELS } from "@/lib/ug";
import { UgProgressModal, UgRepeatReportModal } from "@/components/ui/ug-progress";
import { useRole } from "@/stores/auth.store";

// UG Professional Year: an administrator explicitly assigns each UG student's current professional year (1st–4th; the 4th includes the
// additional six months). Assigning a year auto-enrols the student into the published UG offerings of that year (idempotent, never removes).

interface Programme { id: string; name: string }
interface UgStudent { id: string; name: string; roll: string | null; email: string | null; program_id: string | null; program: string | null; is_active: boolean; college_id?: string | null; college?: string | null; professional_year: number | null; professional_year_label: string | null }
interface BulkResult { assigned: { student_id: string; professional_year: number; previous: number | null; enrolled_now: number }[]; errors: { student_id: string; detail: string }[] }

const YEARS = [1, 2, 3, 4];
const errText = (e: unknown) => (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "The request failed.";

export default function UgStudentsPage() {
  const qc = useQueryClient();
  const [programId, setProgramId] = useState("");
  const [yearFilter, setYearFilter] = useState(""); // "" all, "none" unassigned, 1-4
  const [search, setSearch] = useState("");
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [bulkYear, setBulkYear] = useState("1");
  const [remark, setRemark] = useState("");
  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const [progressFor, setProgressFor] = useState<UgStudent | null>(null);
  const [collegeId, setCollegeId] = useState("");   // UG students belong to a COLLEGE (not a department)
  const [showRepeats, setShowRepeats] = useState(false);
  const role = useRole();

  const { data: programmes = [] } = useQuery<Programme[]>({ queryKey: ["ug-programmes"], queryFn: async () => (await api.get("/ug/programmes")).data });
  const { data: students = [], isLoading, isError } = useQuery<UgStudent[]>({
    queryKey: ["ug-students", programId, collegeId],
    queryFn: async () => (await api.get("/ug/students", { params: { ...(programId ? { program_id: programId } : {}), ...(collegeId ? { college_id: collegeId } : {}) } })).data,
  });
  // College options: the colleges of the UG students in scope (kept while a college filter is applied, so the choice never disappears).
  const [knownColleges, setKnownColleges] = useState<Record<string, string>>({});
  const missing = students.filter((s) => s.college_id && s.college && !knownColleges[s.college_id]);
  if (missing.length) setKnownColleges((k) => ({ ...k, ...Object.fromEntries(missing.map((s) => [s.college_id!, s.college!])) }));

  const rows = useMemo(() => {
    const q = search.trim().toLowerCase();
    return students.filter((s) => {
      if (yearFilter === "none" ? s.professional_year != null : yearFilter ? s.professional_year !== parseInt(yearFilter, 10) : false) return false;
      return !q || [s.name, s.roll, s.email].some((v) => (v ?? "").toLowerCase().includes(q));
    });
  }, [students, search, yearFilter]);

  const done = (res: BulkResult) => {
    const enrolled = res.assigned.reduce((n, a) => n + (a.enrolled_now ?? 0), 0);
    if (res.assigned.length) toast.success(`Professional year assigned to ${res.assigned.length} student(s); ${enrolled} new enrolment(s).`);
    const errs: Record<string, string> = {};
    res.errors.forEach((e) => { errs[e.student_id] = e.detail; });
    setRowErrors(errs);
    if (res.errors.length) toast.error(`${res.errors.length} student(s) could not be updated — see the rows marked in red.`);
    setSelected(new Set());
    qc.invalidateQueries({ queryKey: ["ug-students"] });
  };

  const bulk = useMutation({
    mutationFn: async () => (await api.post("/ug/students/professional-year", { student_ids: [...selected], professional_year: parseInt(bulkYear, 10), remark: remark.trim() || null })).data as BulkResult,
    onSuccess: done,
    onError: (e) => toast.error(errText(e)),
  });
  const single = useMutation({
    mutationFn: async (v: { id: string; year: number }) => (await api.put(`/ug/students/${v.id}/professional-year`, { professional_year: v.year, remark: remark.trim() || null })).data as { student_id: string; professional_year: number; previous: number | null; enrolled_now: number },
    onSuccess: (r) => {
      toast.success(`Professional year set; ${r.enrolled_now} new enrolment(s).`);
      setRowErrors((p) => { const n = { ...p }; delete n[r.student_id]; return n; });
      qc.invalidateQueries({ queryKey: ["ug-students"] });
    },
    onError: (e, v) => { setRowErrors((p) => ({ ...p, [v.id]: errText(e) })); toast.error(errText(e)); },
  });

  const allSelected = rows.length > 0 && rows.every((r) => selected.has(r.id));
  const toggleAll = () => setSelected(allSelected ? new Set() : new Set(rows.map((r) => r.id)));
  const toggle = (id: string) => setSelected((p) => { const n = new Set(p); if (n.has(id)) n.delete(id); else n.add(id); return n; });
  const th = "text-left px-4 py-3 font-semibold text-gray-700";
  const sel = "border border-gray-200 rounded-xl px-3 py-2.5 text-base focus:outline-none";

  return (
    <div className="p-6 w-full">
      <div className="mb-6">
        <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><GraduationCap size={24} className="text-[#0D6E6E]" />UG Professional Year</h1>
        <p className="text-gray-700 text-base mt-1">Assign each UG student’s current professional year. Students are enrolled automatically in the published offerings of that year (existing enrolments are never removed).</p>
      </div>

      <div className="flex flex-wrap gap-3 mb-4 items-center">
        <select value={programId} onChange={(e) => { setProgramId(e.target.value); setSelected(new Set()); }} className={sel} aria-label="Programme">
          <option value="">All programmes</option>
          {programmes.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        <select value={collegeId} onChange={(e) => { setCollegeId(e.target.value); setSelected(new Set()); }} className={sel} aria-label="College">
          <option value="">All colleges</option>
          {Object.entries(knownColleges).sort((a, b) => a[1].localeCompare(b[1])).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
        </select>
        <select value={yearFilter} onChange={(e) => setYearFilter(e.target.value)} className={sel} aria-label="Professional year">
          <option value="">All years</option>
          <option value="none">Unassigned</option>
          {YEARS.map((y) => <option key={y} value={y}>{UG_YEAR_LABELS[y]}</option>)}
        </select>
        <div className="relative">
          <Search size={16} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
          <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Name, roll number or e-mail" className={`${sel} pl-9 w-72`} />
        </div>
        {role === "super_admin" && <button onClick={() => setShowRepeats(true)} className="ml-auto px-4 py-2.5 border border-[#0D6E6E] text-[#0D6E6E] font-semibold rounded-xl hover:bg-[#E6F4F4]">Whole-year repeat report</button>}
      </div>

      <div className="flex flex-wrap gap-3 mb-4 items-center bg-gray-50 border border-gray-200 rounded-2xl p-3">
        <span className="text-sm font-semibold text-gray-700">{selected.size} selected</span>
        <select value={bulkYear} onChange={(e) => setBulkYear(e.target.value)} className={sel} aria-label="Year to assign">
          {YEARS.map((y) => <option key={y} value={y}>{UG_YEAR_LABELS[y]}</option>)}
        </select>
        <input value={remark} onChange={(e) => setRemark(e.target.value)} placeholder="Remark (optional)" className={`${sel} w-64`} />
        <button disabled={!selected.size || bulk.isPending} onClick={() => bulk.mutate()} className="px-4 py-2.5 bg-[#0D6E6E] text-white font-semibold rounded-xl disabled:opacity-50 flex items-center gap-2">
          {bulk.isPending && <Loader2 size={14} className="animate-spin" />}Assign to selected
        </button>
      </div>

      <div className="bg-white rounded-2xl border border-gray-200 overflow-auto max-h-[65vh]">
        {isLoading ? <div className="flex items-center justify-center py-16 text-gray-600"><Loader2 className="animate-spin mr-2" />Loading…</div>
          : isError ? <div className="text-center py-14 text-red-600">Could not load UG students.</div>
          : rows.length === 0 ? <div className="text-center py-14 text-gray-600">No UG students match the filters.</div>
          : (
            <table className="w-full text-sm">
              <thead className="bg-gray-50 border-b border-gray-200 sticky top-0 z-10"><tr>
                <th className={th}><input type="checkbox" checked={allSelected} onChange={toggleAll} aria-label="Select all" /></th>
                {["Student", "Roll No", "College", "Programme", "Professional year", "Change", "Progress"].map((h) => <th key={h} className={th}>{h}</th>)}
              </tr></thead>
              <tbody>
                {rows.map((s, i) => (
                  <tr key={s.id} className={rowErrors[s.id] ? "bg-red-50" : i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                    <td className="px-4 py-3"><input type="checkbox" checked={selected.has(s.id)} onChange={() => toggle(s.id)} aria-label={`Select ${s.name}`} /></td>
                    <td className="px-4 py-3">{s.name}{!s.is_active && <span className="ml-2 text-xs text-gray-500">(inactive)</span>}{rowErrors[s.id] && <span className="block text-xs text-red-600">{rowErrors[s.id]}</span>}</td>
                    <td className="px-4 py-3">{s.roll ?? "—"}</td>
                    <td className="px-4 py-3">{s.college ?? "—"}</td>
                    <td className="px-4 py-3">{s.program ?? "—"}</td>
                    <td className="px-4 py-3">{s.professional_year ? (s.professional_year_label ?? UG_YEAR_LABELS[s.professional_year]) : <span className="text-amber-700">Not assigned</span>}</td>
                    <td className="px-4 py-3">
                      <select value="" disabled={single.isPending} onChange={(e) => e.target.value && single.mutate({ id: s.id, year: parseInt(e.target.value, 10) })} className="border border-gray-200 rounded-lg px-2 py-1.5 text-sm" aria-label={`Set year for ${s.name}`}>
                        <option value="">Set year…</option>
                        {YEARS.map((y) => <option key={y} value={y}>{UG_YEAR_LABELS[y]}</option>)}
                      </select>
                    </td>
                    <td className="px-4 py-3">{s.professional_year && <button onClick={() => setProgressFor(s)} className="px-3 py-1.5 text-sm font-semibold text-[#0D6E6E] border border-[#0D6E6E] rounded-lg hover:bg-[#E6F4F4]">View</button>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
      </div>
      {showRepeats && <UgRepeatReportModal onClose={() => setShowRepeats(false)} />}
      {progressFor && <UgProgressModal studentId={progressFor.id} name={progressFor.name} onClose={() => setProgressFor(null)} />}
    </div>
  );
}
