"use client";
import { useState } from "react";
import { Eye } from "lucide-react";
import { PdfPreviewModal } from "@/components/ui/synopsis-parts";
// Shared building blocks for the Student Progress Report module (the student's own page +
// the shared approver inbox). Everything shown here is returned by the backend; nothing is
// derived or trusted client-side. Session Year/Session Semester are computed server-side
// from `semester_completed` and simply displayed here — never recomputed on the client.

export interface ProgressReportStage {
  sequence: number; stage_type: string; role_label: string; assigned_to: string | null; status: string;
  acted_by: string | null; acted_role: string | null; acted_department: string | null; acted_at: string | null;
  remark: string | null; requires_otp: boolean;
}
export interface RevertInfo { reverted_by: string | null; role: string | null; department: string | null; reverted_at: string | null; remark: string | null }
export interface ProceedingsInfo { id: string; version: number; original_filename: string; uploaded_at: string | null }
export interface ProgressReportDetail {
  id: string; status: string; status_label: string;
  student: { name: string; roll_no: string | null; program_name: string | null };
  academic_year_id: string; academic_year: string | null;
  semester_id: string; semester_name: string | null;
  period_from: string | null; period_to: string | null;
  semester_completed: number | null; session_year: string | null; session_semester: string | null;
  total_courses: number | null; total_credits_programme: number | null;
  current_semester_courses: number | null; current_semester_credits: number | null;
  courses_completed_till_date: number | null; credits_completed_till_date: number | null;
  research_title: string | null; research_progress: string | null;
  leave_availed: string | null; fellowship_stipend: string | null;
  // Student-entered (CORRECTED — these were mistakenly Major-Advisor-only before; AVFU
  // clarified they belong to the student). Wire value is the closed "Yes"/"No" vocabulary,
  // never a raw boolean or free text.
  expected_completion: "Yes" | "No" | null; completion_delay_reason: string | null;
  is_owner: boolean; can_edit: boolean;
  revert_info: RevertInfo | null;
  current_cycle_number: number | null;
  stages: ProgressReportStage[]; history: (ProgressReportStage & { cycle_number: number })[];
  my_pending_stage: { stage_type: string; role_label: string; requires_otp: boolean } | null;
  proceedings?: ProceedingsInfo | null;
  // Major Advisor's own fields (CORRECTED — the actual Major Advisor fields). Genuinely ABSENT
  // from the response for a Student viewer (confidentiality-by-omission), present read-only for
  // every other authorized viewer; `can_edit_advisor_fields` is true only for the current live
  // Major Advisor while the report is at their stage.
  advisory_remark?: string | null; overall_progress?: string | null; student_conduct?: string | null;
  can_edit_advisor_fields?: boolean;
  submitted_at: string | null; approved_at: string | null;
  submissions: { cycle_number: number; submitted_at: string | null }[];
  // BUSINESS_LOGIC.md AW.3 — approvers only (absent for the student)
  can_edit_as_incharge?: boolean;
  record_changes?: { by: string | null; at: string | null; changes: { field: string; old: unknown; new: unknown }[] }[];
}

// Same format as the PDF (BUSINESS_LOGIC.md AW): 26-Nov-2026 / 26-Nov-2026 12:24 AM IST, always in Indian time.
const IST = (iso: string, opts: Intl.DateTimeFormatOptions) =>
  Object.fromEntries(new Intl.DateTimeFormat("en-GB", { timeZone: "Asia/Kolkata", ...opts }).formatToParts(new Date(iso)).map((p) => [p.type, p.value]));

export function formatDate(iso: string | null | undefined): string {
  if (!iso) return "—";
  const p = IST(iso, { day: "2-digit", month: "short", year: "numeric" });
  return `${p.day}-${p.month}-${p.year}`;
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const p = IST(iso, { day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", hour12: true });
  return `${p.day}-${p.month}-${p.year} ${p.hour}:${p.minute} ${String(p.dayPeriod).toUpperCase()} IST`;
}

export function apiErrorMessage(e: unknown, fallback: string): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail[0]?.msg) return String(detail[0].msg);
  return fallback;
}

const STATUS_STYLE: Record<string, string> = {
  draft: "bg-gray-100 text-gray-700",
  reverted: "bg-red-100 text-red-700",
  approved: "bg-green-100 text-green-700",
};

export function ProgressReportStatusBadge({ status, label }: { status: string; label: string }) {
  const style = STATUS_STYLE[status] ?? "bg-amber-100 text-amber-800";
  return <span className={`inline-flex px-2.5 py-1 rounded-full text-sm font-semibold ${style}`}>{label}</span>;
}

export function StageBadge({ stage }: { stage: ProgressReportStage }) {
  const { status, requires_otp: signs } = stage;
  if (status === "approved") return <span className="text-green-700 text-sm font-semibold">{signs ? "✓ Signed" : "✓ Approved"}</span>;
  if (status === "reverted") return <span className="text-red-600 text-sm font-semibold">✗ Reverted</span>;
  if (status === "cancelled") return <span className="text-gray-400 text-sm">—</span>;
  return <span className="text-amber-600 text-sm font-semibold">Pending</span>;
}

export function StudentInfoCard({ r }: { r: ProgressReportDetail }) {
  const rows: [string, string | null][] = [
    ["Roll No", r.student.roll_no], ["Name", r.student.name], ["Programme of Study", r.student.program_name],
  ];
  return (
    <div className="bg-white rounded-2xl border border-gray-200 p-5 grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-2 text-sm">
      {rows.map(([label, value]) => (
        <p key={label}><span className="font-semibold text-gray-700">{label}:</span> <span className="text-gray-900">{value || "—"}</span></p>
      ))}
    </div>
  );
}

export function StageTimeline({ stages }: { stages: ProgressReportStage[] }) {
  return (
    <div className="bg-white rounded-2xl border border-gray-200 overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="bg-gray-50 border-b border-gray-200">
          <tr>{["Stage", "Assigned To", "Status", "Acted By", "When"].map((h) => <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>)}</tr>
        </thead>
        <tbody>
          {stages.map((s) => (
            <tr key={s.sequence} className="border-b border-gray-50 last:border-0">
              <td className="px-4 py-2.5 font-semibold">{s.role_label}</td>
              <td className="px-4 py-2.5 text-gray-700">{s.assigned_to ?? "—"}</td>
              <td className="px-4 py-2.5"><StageBadge stage={s} /></td>
              <td className="px-4 py-2.5 text-gray-700">{s.status === "approved" || s.status === "reverted" ? s.acted_by : "—"}</td>
              <td className="px-4 py-2.5 text-gray-500">{formatDateTime(s.acted_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function ApprovalHistoryTable({ history }: { history: (ProgressReportStage & { cycle_number: number })[] }) {
  const acted = history.filter((h) => h.status === "approved" || h.status === "reverted");
  return (
    <div className="bg-white rounded-2xl border border-gray-200 overflow-x-auto">
      <table className="w-full text-sm">
        <thead className="bg-gray-50 border-b border-gray-200">
          <tr>{["Role / Person", "Action", "Date", "Remark"].map((h) => <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>)}</tr>
        </thead>
        <tbody>
          {acted.map((h, i) => (
            <tr key={i} className="border-b border-gray-50 last:border-0">
              <td className="px-4 py-2.5 font-semibold text-gray-800">{h.acted_by ?? h.role_label}</td>
              <td className="px-4 py-2.5">{h.status === "approved" ? <span className="text-green-700 font-semibold">Approved</span> : <span className="text-red-600 font-semibold">Reverted</span>}</td>
              <td className="px-4 py-2.5 text-gray-500">{formatDateTime(h.acted_at)}</td>
              <td className="px-4 py-2.5 text-gray-700">{h.remark || "—"}</td>
            </tr>
          ))}
          {acted.length === 0 && <tr><td colSpan={4} className="px-4 py-4 text-gray-500 text-center">No approval action recorded yet.</td></tr>}
        </tbody>
      </table>
    </div>
  );
}

export function RevertNotice({ info }: { info: RevertInfo }) {
  const rows: [string, string][] = [
    ["Reverted By", info.reverted_by ?? "—"],
    ["Role", `${info.role ?? "—"}${info.department ? ` (${info.department})` : ""}`],
    ["Date", formatDateTime(info.reverted_at)],
  ];
  return (
    <div className="rounded-2xl border-2 border-red-300 bg-red-50 p-5" role="alert">
      <h2 className="text-lg font-bold text-red-800 mb-3">Reverted for Correction</h2>
      <dl className="grid grid-cols-1 md:grid-cols-3 gap-3 text-sm mb-3">
        {rows.map(([k, v]) => (
          <div key={k}><dt className="font-semibold text-red-900">{k}</dt><dd className="text-red-950">{v}</dd></div>
        ))}
      </dl>
      <p className="font-semibold text-red-900 text-sm">Remark</p>
      <p className="text-red-950 whitespace-pre-wrap text-base" data-testid="progress-report-revert-remark">{info.remark}</p>
    </div>
  );
}

// Read-only display of the Major Advisor's own three fields — used by every approver AFTER
// the Major Advisor (committee members, HOD, Incharge Academic Cell, DPGS). Never rendered on
// the student's own page at all — the backend never even sends these keys to a student viewer.
export function MajorAdvisorAssessment({ r }: { r: ProgressReportDetail }) {
  const rows: [string, string | null | undefined][] = [
    ["Advisory Remark", r.advisory_remark], ["Overall Progress of the Student", r.overall_progress], ["Student Conduct", r.student_conduct],
  ];
  return (
    <div className="bg-white rounded-2xl border border-gray-200 p-5 space-y-3">
      <p className="text-sm font-semibold text-gray-700">Major Advisor Assessment</p>
      {rows.map(([label, value]) => (
        <div key={label}>
          <p className="text-xs font-semibold text-gray-500">{label}:</p>
          <p className="text-sm text-gray-800 whitespace-pre-wrap">{value || "—"}</p>
        </div>
      ))}
    </div>
  );
}

// BUSINESS_LOGIC.md AW.4 — latest submission time, plus every earlier (re)submission.
export function SubmissionInfo({ r }: { r: ProgressReportDetail }) {
  if (!r.submitted_at) return null;
  const earlier = r.submissions.slice(0, -1);
  return (
    <div className="text-sm text-gray-700">
      <p><span className="font-semibold">Submitted on:</span> {formatDateTime(r.submitted_at)}{r.submissions.length > 1 ? ` (submission ${r.submissions.length})` : ""}</p>
      {earlier.length > 0 && <p className="text-xs text-gray-500">Earlier: {earlier.map((x) => `#${x.cycle_number} ${formatDateTime(x.submitted_at)}`).join(" · ")}</p>}
    </div>
  );
}

// BUSINESS_LOGIC.md AW.2 — "Preview Progress Report" opens the PDF generated from the current record.
export function PreviewReportButton({ r }: { r: ProgressReportDetail }) {
  const [open, setOpen] = useState(false);
  if (!r.submitted_at) return null;
  return (
    <>
      <button onClick={() => setOpen(true)}
        className="inline-flex items-center gap-1.5 px-4 py-2 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl text-sm font-semibold hover:bg-[#E6F4F4]">
        <Eye size={15} /> Preview Progress Report
      </button>
      {open && <PdfPreviewModal title="Progress Report" path={`/progress-reports/${r.id}/document`} params={{ inline: "true" }}
        filename={`Progress-Report-${(r.student.roll_no ?? r.id).replace(/[^a-zA-Z0-9_-]/g, "-")}.pdf`} onClose={() => setOpen(false)} />}
    </>
  );
}

// BUSINESS_LOGIC.md AW.3 — corrections made by the Incharge Academic Cell (approvers only).
export function RecordChanges({ r }: { r: ProgressReportDetail }) {
  if (!r.record_changes?.length) return null;
  const show = (v: unknown) => (v === null || v === undefined || v === "" ? "—" : String(v));
  return (
    <div className="bg-amber-50 border border-amber-200 rounded-2xl p-4 space-y-2 text-sm">
      <p className="font-bold text-amber-900">Record updated by the Incharge Academic Cell</p>
      {r.record_changes.map((c, i) => (
        <div key={i}>
          <p className="text-xs text-amber-900">{c.by ?? "—"} · {formatDateTime(c.at)}</p>
          <ul className="list-disc pl-5 text-gray-800">
            {c.changes.map((x) => <li key={x.field}><span className="font-semibold">{x.field}:</span> {show(x.old)} → {show(x.new)}</li>)}
          </ul>
        </div>
      ))}
    </div>
  );
}
