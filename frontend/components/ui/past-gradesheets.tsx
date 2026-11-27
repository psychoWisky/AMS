"use client";
// Past Gradesheets (BUSINESS_LOGIC.md AX.10): every submitted gradesheet the user may view, with its latest decision.
// Open goes to the existing gradesheet view (approval history inside); the PDF is the existing document.
import { useState } from "react";
import { useRouter } from "next/navigation";
import { useQuery } from "@tanstack/react-query";
import { Eye, FileText, History, Loader2, Search, X } from "lucide-react";
import { api } from "@/services/api";
import { GRADESHEET_TYPE_LABELS, GradesheetStatusBadge, PdfPreviewModal, formatDateTime, type SheetRow } from "@/components/ui/gradesheet-parts";

interface Row extends SheetRow {
  finalized_at: string | null; submissions: number;
  last_decision: { action: string; by: string | null; at: string | null; remark: string | null } | null;
}

export function PastGradesheetsButton() {
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const [year, setYear] = useState("");
  const [sem, setSem] = useState("");
  const [status, setStatus] = useState("");
  const [pdf, setPdf] = useState<Row | null>(null);
  const { data = [], isLoading } = useQuery<Row[]>({
    queryKey: ["gs-history-all"], queryFn: async () => (await api.get("/grading/history")).data, enabled: open,
  });
  const uniq = (k: "academic_year" | "semester" | "status") => [...new Set(data.map((r) => r[k]).filter(Boolean) as string[])];
  const needle = q.trim().toLowerCase();
  const rows = data.filter((r) => (!year || r.academic_year === year) && (!sem || r.semester === sem) && (!status || r.status === status)
    && (!needle || [r.course_number, r.course_title, r.teacher, r.department].some((v) => (v ?? "").toLowerCase().includes(needle))));
  const select = (label: string, value: string, set: (v: string) => void, opts: string[]) => (
    <select value={value} onChange={(e) => set(e.target.value)} aria-label={label} className="border border-gray-300 rounded-xl px-3 py-2 text-sm">
      <option value="">{label}: All</option>{opts.map((o) => <option key={o} value={o}>{o}</option>)}
    </select>
  );
  return (
    <>
      <button onClick={() => setOpen(true)} className="inline-flex items-center gap-1.5 px-4 py-2 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl text-sm font-semibold hover:bg-[#E6F4F4]">
        <History size={15} /> Past Gradesheets
      </button>
      {open && (
        <div className="fixed inset-0 bg-black/40 z-[60] flex items-center justify-center p-4" onClick={() => setOpen(false)}>
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-6xl p-6 space-y-4 max-h-[90vh] flex flex-col" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <h3 className="text-xl font-bold text-gray-900 flex items-center gap-2"><History size={20} className="text-[#0D6E6E]" />Past Gradesheets</h3>
              <button onClick={() => setOpen(false)} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
            </div>
            <div className="flex flex-wrap gap-2 items-center">
              <label className="relative">
                <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
                <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search course, teacher, department" className="pl-9 pr-3 py-2 border border-gray-300 rounded-xl text-sm w-64" />
              </label>
              {select("Academic Year", year, setYear, uniq("academic_year"))}
              {select("Semester", sem, setSem, uniq("semester"))}
              {select("Status", status, setStatus, uniq("status"))}
              <span className="ml-auto text-sm text-gray-600">{rows.length} gradesheet{rows.length === 1 ? "" : "s"}</span>
            </div>
            <div className="overflow-auto border border-gray-200 rounded-xl">
              {isLoading ? <div className="flex justify-center py-12"><Loader2 className="animate-spin text-gray-600" /></div>
                : rows.length === 0 ? <p className="p-8 text-center text-gray-500">No past gradesheets to show.</p> : (
                <table className="w-full text-sm">
                  <thead className="bg-gray-50 sticky top-0"><tr>{["Course", "Type / Teacher", "Year / Semester", "Submitted", "Status", "Last decision", ""].map((h) => (
                    <th key={h} className="text-left px-3 py-2 font-semibold text-gray-600">{h}</th>))}</tr></thead>
                  <tbody>
                    {rows.map((r) => (
                      <tr key={r.id} className="border-t border-gray-100 align-top">
                        <td className="px-3 py-2"><p className="font-semibold">{r.course_number}</p><p className="text-xs text-gray-500">{r.course_title}</p></td>
                        <td className="px-3 py-2">{GRADESHEET_TYPE_LABELS[r.gradesheet_type] ?? r.gradesheet_type}<p className="text-xs text-gray-500">{r.teacher ?? "—"}</p></td>
                        <td className="px-3 py-2">{r.academic_year ?? "—"}<p className="text-xs text-gray-500">{r.semester ?? "—"}</p></td>
                        <td className="px-3 py-2 whitespace-nowrap">{formatDateTime(r.submitted_at)}{r.submissions > 1 && <p className="text-xs text-gray-500">{r.submissions} submissions</p>}</td>
                        <td className="px-3 py-2"><GradesheetStatusBadge status={r.status} /></td>
                        <td className="px-3 py-2 text-xs">{r.last_decision ? <>{r.last_decision.action} by {r.last_decision.by ?? "—"}<p className="text-gray-500">{formatDateTime(r.last_decision.at)}</p>{r.last_decision.remark && <p className="text-orange-800">{r.last_decision.remark}</p>}</> : "—"}</td>
                        <td className="px-3 py-2 whitespace-nowrap space-x-1">
                          <button onClick={() => { setOpen(false); router.push(`/grading?sheet=${r.id}`); }} className="inline-flex items-center gap-1 px-2.5 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]"><Eye size={13} /> Open</button>
                          <button onClick={() => setPdf(r)} className="inline-flex items-center gap-1 px-2.5 py-1.5 border border-gray-300 rounded-lg text-xs font-semibold hover:bg-gray-50"><FileText size={13} /> PDF</button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </div>
          </div>
        </div>
      )}
      {pdf && <PdfPreviewModal title={`Gradesheet — ${pdf.course_number}`} path={`/grading/sheets/${pdf.id}/document`} filename={`Gradesheet-${pdf.course_number}.pdf`} onClose={() => setPdf(null)} />}
    </>
  );
}
