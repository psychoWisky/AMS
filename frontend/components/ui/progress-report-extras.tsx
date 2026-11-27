"use client";
// BUSINESS_LOGIC.md AW.3 (Incharge record update) and AW.5 (All Progress Reports history for every role above the student).
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Eye, History, Loader2, Search, X } from "lucide-react";
import { api } from "@/services/api";
import {
  ApprovalHistoryTable, PreviewReportButton, RecordChanges, StageTimeline, SubmissionInfo,
  apiErrorMessage, formatDateTime, type ProgressReportDetail,
} from "@/components/ui/progress-report-parts";

const NUM = ["semester_completed", "total_courses", "total_credits_programme", "current_semester_courses", "current_semester_credits",
  "courses_completed_till_date", "credits_completed_till_date"] as const;
const TEXT = ["research_title", "research_progress", "leave_availed", "fellowship_stipend"] as const;
const LABEL: Record<string, string> = {
  period_from: "Period from", period_to: "Period to", semester_completed: "Semesters completed", total_courses: "Total courses (programme)",
  total_credits_programme: "Total credits (programme)", current_semester_courses: "Courses this semester", current_semester_credits: "Credits this semester",
  courses_completed_till_date: "Courses completed till date", credits_completed_till_date: "Credits completed till date",
  research_title: "Research title", research_progress: "Research progress", leave_availed: "Leave availed", fellowship_stipend: "Fellowship / stipend",
  expected_completion: "Expected to complete on time", completion_delay_reason: "Reason for delay",
};
type Form = Record<string, string>;

function toForm(r: ProgressReportDetail): Form {
  const f: Form = { period_from: r.period_from ?? "", period_to: r.period_to ?? "", expected_completion: r.expected_completion ?? "", completion_delay_reason: r.completion_delay_reason ?? "" };
  for (const k of NUM) f[k] = r[k] === null || r[k] === undefined ? "" : String(r[k]);
  for (const k of TEXT) f[k] = r[k] ?? "";
  return f;
}

/** Incharge Academic Cell: correct the record while the report is at their stage (does not approve it). */
export function InchargeEditForm({ r }: { r: ProgressReportDetail }) {
  const qc = useQueryClient();
  const [form, setForm] = useState<Form>(() => toForm(r));
  const save = useMutation({
    mutationFn: () => {
      const body: Record<string, string | number | null> = {};
      const initial = toForm(r);
      for (const k of Object.keys(form)) {
        if (form[k] === initial[k]) continue;
        body[k] = (NUM as readonly string[]).includes(k) ? (form[k] === "" ? null : Number(form[k])) : form[k] || null;
      }
      return api.patch(`/progress-reports/${r.id}/incharge-fields`, body);
    },
    onSuccess: () => { toast.success("Progress Report record updated. The PDF now shows the new values."); qc.invalidateQueries({ queryKey: ["ams-progress-report-detail-approver", r.id] }); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not update the record.")),
  });
  const field = (k: string, type = "text") => (
    <label key={k} className="block">
      <span className="block text-xs font-semibold text-gray-600 mb-1">{LABEL[k]}</span>
      {k === "research_progress" || k === "completion_delay_reason" ? (
        <textarea rows={3} value={form[k]} onChange={(e) => setForm({ ...form, [k]: e.target.value })} className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm" />
      ) : k === "expected_completion" ? (
        <select value={form[k]} onChange={(e) => setForm({ ...form, [k]: e.target.value })} className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm">
          <option value="">—</option><option value="Yes">Yes</option><option value="No">No</option>
        </select>
      ) : (
        <input type={type} value={form[k]} onChange={(e) => setForm({ ...form, [k]: e.target.value })} className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm" />
      )}
    </label>
  );
  const dirty = JSON.stringify(form) !== JSON.stringify(toForm(r));
  return (
    <div className="border border-[#0D6E6E]/30 bg-[#F3FAFA] rounded-2xl p-4 space-y-3">
      <p className="font-bold text-gray-900">Update record (Incharge Academic Cell)</p>
      <p className="text-xs text-gray-600">Saving updates the report and its PDF; it does not approve. Changes are recorded for the approvers.</p>
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
        {field("period_from", "date")}{field("period_to", "date")}
        {NUM.map((k) => field(k, "number"))}
        {field("research_title")}{field("leave_availed")}{field("fellowship_stipend")}{field("expected_completion")}
      </div>
      {field("research_progress")}
      {form.expected_completion === "No" && field("completion_delay_reason")}
      <button onClick={() => save.mutate()} disabled={!dirty || save.isPending}
        className="px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-50">
        {save.isPending ? "Saving…" : "Save changes"}
      </button>
    </div>
  );
}

interface Row {
  report_id: string; student_name: string; student_roll: string | null; academic_year: string | null; semester_name: string | null;
  status: string; status_label: string; submitted_at: string | null; approved_at: string | null; submissions: number;
  last_decision: { action: string; by: string | null; role: string; at: string | null; remark: string | null } | null;
}

function Details({ id, onClose }: { id: string; onClose: () => void }) {
  const { data: r } = useQuery<ProgressReportDetail>({ queryKey: ["ams-progress-report-detail-approver", id], queryFn: async () => (await api.get(`/progress-reports/${id}`)).data });
  return (
    <div className="fixed inset-0 bg-black/40 z-[70] flex items-center justify-center p-4" onClick={onClose}>
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-4xl p-6 space-y-4 max-h-[90vh] overflow-auto" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 className="text-xl font-bold text-gray-900">{r?.student.name ?? "…"} <span className="text-gray-500 font-mono text-base">{r?.student.roll_no}</span></h3>
            {r && <p className="text-sm text-gray-600">{r.academic_year ?? "—"} · {r.semester_name ?? "—"} · {r.status_label}</p>}
          </div>
          <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
        </div>
        {!r ? <div className="flex justify-center py-10"><Loader2 className="animate-spin text-gray-600" /></div> : (
          <>
            <div className="flex flex-wrap items-center justify-between gap-3"><SubmissionInfo r={r} /><PreviewReportButton r={r} /></div>
            <RecordChanges r={r} />
            <div><p className="text-sm font-semibold text-gray-700 mb-2">Approval Chain</p><StageTimeline stages={r.stages} /></div>
            <div><p className="text-sm font-semibold text-gray-700 mb-2">Decisions (all submissions)</p><ApprovalHistoryTable history={r.history} /></div>
          </>
        )}
      </div>
    </div>
  );
}

export function AllProgressReportsButton() {
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const [year, setYear] = useState("");
  const [sem, setSem] = useState("");
  const [status, setStatus] = useState("");
  const [details, setDetails] = useState<string | null>(null);
  const { data = [], isLoading } = useQuery<Row[]>({
    queryKey: ["ams-progress-report-all"], queryFn: async () => (await api.get("/progress-reports/all")).data, enabled: open,
  });
  const uniq = (k: "academic_year" | "semester_name" | "status_label") => [...new Set(data.map((r) => r[k]).filter(Boolean) as string[])];
  const needle = q.trim().toLowerCase();
  const rows = data.filter((r) => (!year || r.academic_year === year) && (!sem || r.semester_name === sem) && (!status || r.status_label === status)
    && (!needle || [r.student_name, r.student_roll].some((v) => (v ?? "").toLowerCase().includes(needle))));
  const select = (label: string, value: string, set: (v: string) => void, opts: string[]) => (
    <select value={value} onChange={(e) => set(e.target.value)} aria-label={label} className="border border-gray-300 rounded-xl px-3 py-2 text-sm">
      <option value="">{label}: All</option>{opts.map((o) => <option key={o} value={o}>{o}</option>)}
    </select>
  );
  return (
    <>
      <button onClick={() => setOpen(true)} className="inline-flex items-center gap-1.5 px-4 py-2 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl text-sm font-semibold hover:bg-[#E6F4F4]">
        <History size={15} /> All Progress Reports
      </button>
      {open && (
        <div className="fixed inset-0 bg-black/40 z-[60] flex items-center justify-center p-4" onClick={() => setOpen(false)}>
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-6xl p-6 space-y-4 max-h-[90vh] flex flex-col" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <h3 className="text-xl font-bold text-gray-900 flex items-center gap-2"><History size={20} className="text-[#0D6E6E]" />All Progress Reports</h3>
              <button onClick={() => setOpen(false)} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
            </div>
            <div className="flex flex-wrap gap-2 items-center">
              <label className="relative">
                <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
                <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search student, roll no." className="pl-9 pr-3 py-2 border border-gray-300 rounded-xl text-sm w-60" />
              </label>
              {select("Academic Year", year, setYear, uniq("academic_year"))}
              {select("Semester", sem, setSem, uniq("semester_name"))}
              {select("Status", status, setStatus, uniq("status_label"))}
              <span className="ml-auto text-sm text-gray-600">{rows.length} report{rows.length === 1 ? "" : "s"}</span>
            </div>
            <div className="overflow-auto border border-gray-200 rounded-xl">
              {isLoading ? <div className="flex justify-center py-12"><Loader2 className="animate-spin text-gray-600" /></div>
                : rows.length === 0 ? <p className="p-8 text-center text-gray-500">No Progress Reports to show.</p> : (
                <table className="w-full text-sm">
                  <thead className="bg-gray-50 sticky top-0"><tr>{["Student", "Academic Year / Semester", "Submitted", "Status", "Last decision", ""].map((h) => (
                    <th key={h} className="text-left px-3 py-2 font-semibold text-gray-600">{h}</th>))}</tr></thead>
                  <tbody>
                    {rows.map((r) => (
                      <tr key={r.report_id} className="border-t border-gray-100 align-top">
                        <td className="px-3 py-2"><p className="font-semibold">{r.student_name}</p><p className="text-xs text-gray-500 font-mono">{r.student_roll}</p></td>
                        <td className="px-3 py-2">{r.academic_year ?? "—"}<p className="text-xs text-gray-500">{r.semester_name ?? "—"}</p></td>
                        <td className="px-3 py-2 whitespace-nowrap">{formatDateTime(r.submitted_at)}{r.submissions > 1 && <p className="text-xs text-gray-500">{r.submissions} submissions</p>}</td>
                        <td className="px-3 py-2"><span className={`px-2 py-0.5 rounded-full text-xs font-semibold ${r.status === "approved" ? "bg-green-100 text-green-700" : r.status === "reverted" ? "bg-orange-100 text-orange-800" : "bg-amber-100 text-amber-800"}`}>{r.status_label}</span></td>
                        <td className="px-3 py-2 text-xs">{r.last_decision ? <>{r.last_decision.action} by {r.last_decision.by ?? r.last_decision.role}<p className="text-gray-500">{formatDateTime(r.last_decision.at)}</p>{r.last_decision.remark && <p className="text-orange-800">{r.last_decision.remark}</p>}</> : "—"}</td>
                        <td className="px-3 py-2">
                          <button onClick={() => setDetails(r.report_id)} className="flex items-center gap-1 px-3 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]">
                            <Eye size={13} /> Details
                          </button>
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
      {details && <Details id={details} onClose={() => setDetails(null)} />}
    </>
  );
}
