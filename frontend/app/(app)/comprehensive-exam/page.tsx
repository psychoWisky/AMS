"use client";
import { useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/services/api";
import { useRole } from "@/stores/auth.store";
import { toast } from "sonner";
import { ClipboardCheck, Loader2, Plus, X, Eye, UserCheck } from "lucide-react";
import {
  ApplicationListItem, ComprehensiveExamStatusBadge, apiErrorMessage, PanelPendingRow, PANEL_STAGE_LABELS,
} from "@/components/ui/comprehensive-exam-parts";
import { INCHARGE_ROLES, levelLabel } from "@/lib/utils";
import { DetailModal } from "@/components/ui/comprehensive-exam-detail";

// Comprehensive Examination — one page serves the student (own application) and every
// approver role (Major Advisor/HOD/Incharge Academic Cell/DPGS/Vice Chancellor), exactly like
// Advisory Committee's research/page.tsx. Backend endpoints are role-scoped independently —
// this page never filters for security, only for the right UI.

const APPLICATION_TYPE_OPTIONS = ["APPLICATION FOR HOLDING COMPREHENSIVE EXAMINATION"];

export default function ComprehensiveExamPage() {
  const role = useRole();
  return role === "student" ? <StudentView /> : <ApproverView />;
}

// ── Student view ──────────────────────────────────────────────────────────────

function StudentView() {
  const qc = useQueryClient();
  const [showCreate, setShowCreate] = useState(false);
  const [selectedType, setSelectedType] = useState(APPLICATION_TYPE_OPTIONS[0]);
  const [openId, setOpenId] = useState<string | null>(null);
  const [receipt, setReceipt] = useState<File | null>(null);

  const { data: applications = [], isLoading } = useQuery<ApplicationListItem[]>({
    queryKey: ["ams-comp-exam-applications"],
    queryFn: async () => (await api.get("/comprehensive-exam/applications")).data,
  });

  const create = useMutation({
    mutationFn: () => {
      const fd = new FormData();
      if (receipt) fd.append("receipt", receipt);
      return api.post("/comprehensive-exam/applications", fd, { headers: { "Content-Type": "multipart/form-data" } });
    },
    onSuccess: () => {
      toast.success("Application submitted.");
      setReceipt(null);
      qc.invalidateQueries({ queryKey: ["ams-comp-exam-applications"] });
      setShowCreate(false);
    },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to submit application.")),
  });

  return (
    <div className="p-6 w-full space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><ClipboardCheck size={24} className="text-[#0D6E6E]" />Comprehensive Examination</h1>
          <p className="text-gray-600 text-base mt-1">Application, Viva, and Viva Report status.</p>
        </div>
        {applications.length === 0 && (
          <button onClick={() => setShowCreate(true)} className="flex items-center gap-2 px-4 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-semibold text-base hover:bg-[#178F8F]">
            <Plus size={16} /> Create Application
          </button>
        )}
      </div>

      {isLoading ? (
        <div className="flex justify-center py-16"><Loader2 className="animate-spin text-gray-600" /></div>
      ) : applications.length === 0 ? (
        <div className="bg-white rounded-2xl border border-gray-200 p-12 text-center text-gray-500">No Comprehensive Examination application yet.</div>
      ) : (
        <div className="bg-white rounded-2xl border border-gray-200 overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-b border-gray-200"><tr>{["Sl No.", "Application", "Status", "Action"].map((h) => <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>)}</tr></thead>
            <tbody>
              {applications.map((a, i) => (
                <tr key={a.id} className="border-b border-gray-50 last:border-0">
                  <td className="px-4 py-2.5">{i + 1}</td>
                  <td className="px-4 py-2.5 font-semibold text-gray-800">{a.application_label}</td>
                  <td className="px-4 py-2.5"><ComprehensiveExamStatusBadge status={a.status} />{a.needs_my_signature && <span className="ml-2 px-2 py-0.5 rounded bg-amber-100 text-amber-700 text-xs font-semibold">Awaiting your signature</span>}</td>
                  <td className="px-4 py-2.5">
                    <button onClick={() => setOpenId(a.id)} className="flex items-center gap-1.5 px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]">
                      <Eye size={13} /> View Details
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {showCreate && (
        <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4" onClick={() => setShowCreate(false)}>
          <div className="bg-white rounded-2xl max-w-lg w-full p-6 space-y-4" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <h3 className="text-lg font-bold text-gray-900">Create Comprehensive Exam Application</h3>
              <button onClick={() => setShowCreate(false)} aria-label="Close"><X size={20} className="text-gray-400 hover:text-gray-700" /></button>
            </div>
            <div>
              <label className="block text-sm font-semibold text-gray-700 mb-1">Select Application</label>
              <select value={selectedType} onChange={(e) => setSelectedType(e.target.value)}
                className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                {APPLICATION_TYPE_OPTIONS.map((t) => <option key={t} value={t}>{t}</option>)}
              </select>
              <p className="text-xs text-gray-500 mt-2">Eligibility (PhD: Major ≥ 12, Minor ≥ 6 credits; PG: Major ≥ 20, Minor ≥ 8; excluding research) is verified automatically by the server.</p>
            </div>
            <div>
              <label className="block text-sm font-semibold text-gray-700 mb-1">Payment Receipt <span className="text-red-600">*</span></label>
              <input type="file" accept=".pdf,.docx,.jpg,.jpeg,.png" onChange={(e) => setReceipt(e.target.files?.[0] ?? null)}
                className="w-full text-sm border border-gray-300 rounded-xl px-3 py-2" />
              <p className="text-xs text-gray-500 mt-1">Accepted: PDF, Word (.docx), JPG, PNG. Required before you can submit.</p>
            </div>
            <div className="flex justify-end gap-3">
              <button onClick={() => setShowCreate(false)} className="px-4 py-2 border border-gray-200 rounded-xl text-sm font-semibold text-gray-700 hover:bg-gray-50">Close</button>
              <button onClick={() => create.mutate()} disabled={create.isPending || !receipt} className="px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-50">
                {create.isPending ? "Saving…" : "Save Changes"}
              </button>
            </div>
          </div>
        </div>
      )}

      {openId && <DetailModal applicationId={openId} onClose={() => setOpenId(null)} />}
    </div>
  );
}

// ── Approver view (Major Advisor / HOD / Incharge / DPGS / Vice Chancellor) ───────────────

const _PANEL_ROLES = ["hod", ...INCHARGE_ROLES, "dpgs", "vice_chancellor"];

const _REPORT_ROLES = ["hod", ...INCHARGE_ROLES, "dpgs", "super_admin"];
const _REPORT_STAGES = ["hod_pending", "incharge_pending", "dpgs_pending", "approved"];

function ApproverView() {
  const role = useRole();
  const [openId, setOpenId] = useState<string | null>(null);
  const { data: applications = [], isLoading } = useQuery<ApplicationListItem[]>({
    queryKey: ["ams-comp-exam-applications"],
    queryFn: async () => (await api.get("/comprehensive-exam/applications")).data,
  });
  const { data: panels = [], isLoading: panelsLoading } = useQuery<PanelPendingRow[]>({
    queryKey: ["ams-comp-exam-panel-pending"],
    queryFn: async () => (await api.get("/comprehensive-exam/external-panel/pending-approvals")).data,
    enabled: _PANEL_ROLES.includes(role ?? ""),
  });

  const vivaReports = applications.filter((a) => _REPORT_STAGES.includes(a.viva_report_status ?? ""));

  return (
    <div className="p-6 w-full space-y-8">
      <div>
        <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><ClipboardCheck size={24} className="text-[#0D6E6E]" />Comprehensive Examination</h1>
        <p className="text-gray-600 text-base mt-1">Applications relevant to your role.</p>
      </div>

      {isLoading ? (
        <div className="flex justify-center py-16"><Loader2 className="animate-spin text-gray-600" /></div>
      ) : applications.length === 0 ? (
        <div className="bg-white rounded-2xl border border-gray-200 p-12 text-center text-gray-500">Nothing pending your review right now.</div>
      ) : (
        <div className="bg-white rounded-2xl border border-gray-200 overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-b border-gray-200"><tr>{["Student", "Roll No.", "Degree", "Status", "Action"].map((h) => <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>)}</tr></thead>
            <tbody>
              {applications.map((a) => (
                <tr key={a.id} className="border-b border-gray-50 last:border-0">
                  <td className="px-4 py-2.5 font-semibold text-gray-800">{a.student_name ?? "—"}</td>
                  <td className="px-4 py-2.5 text-gray-600">{a.student_roll ?? "—"}</td>
                  <td className="px-4 py-2.5">{levelLabel(a.degree_level)}</td>
                  <td className="px-4 py-2.5"><ComprehensiveExamStatusBadge status={a.status} />{a.needs_my_signature && <span className="ml-2 px-2 py-0.5 rounded bg-amber-100 text-amber-700 text-xs font-semibold">Awaiting your signature</span>}</td>
                  <td className="px-4 py-2.5">
                    <button onClick={() => setOpenId(a.id)} className="flex items-center gap-1.5 px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]">
                      <Eye size={13} /> View Details
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {_REPORT_ROLES.includes(role ?? "") && !isLoading && (
        <div className="space-y-3">
          <h2 className="text-xl font-bold text-gray-900 flex items-center gap-2"><ClipboardCheck size={20} className="text-[#0D6E6E]" />Internal Viva Reports</h2>
          {vivaReports.length === 0 ? (
            <div className="bg-white rounded-2xl border border-gray-200 p-10 text-center text-gray-500">No Internal Viva Reports are currently available.</div>
          ) : (
            <div className="bg-white rounded-2xl border border-gray-200 overflow-x-auto">
              <table className="w-full text-sm">
                <thead className="bg-gray-50 border-b border-gray-200"><tr>{["Student", "Roll No.", "Degree", "Report Status", "Action"].map((h) => <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>)}</tr></thead>
                <tbody>
                  {vivaReports.map((a) => (
                    <tr key={a.id} className="border-b border-gray-50 last:border-0">
                      <td className="px-4 py-2.5 font-semibold text-gray-800">{a.student_name ?? "—"}</td>
                      <td className="px-4 py-2.5 text-gray-600">{a.student_roll ?? "—"}</td>
                      <td className="px-4 py-2.5">{levelLabel(a.degree_level)}</td>
                      <td className="px-4 py-2.5"><ComprehensiveExamStatusBadge status={a.viva_report_status!} /></td>
                      <td className="px-4 py-2.5">
                        <button onClick={() => setOpenId(a.id)} className="flex items-center gap-1.5 px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]">
                          <Eye size={13} /> View Details
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {/* PhD External Examiner Panel dashboard — only students eligible/in-progress per the
          backend's own authoritative rules (GET /external-panel/pending-approvals); the
          frontend never re-derives eligibility itself. */}
      {_PANEL_ROLES.includes(role ?? "") && (
        <div className="space-y-3">
          <h2 className="text-xl font-bold text-gray-900 flex items-center gap-2"><UserCheck size={20} className="text-[#0D6E6E]" />PhD External Examiner Panels</h2>
          {panelsLoading ? (
            <div className="flex justify-center py-10"><Loader2 className="animate-spin text-gray-600" /></div>
          ) : panels.length === 0 ? (
            <div className="bg-white rounded-2xl border border-gray-200 p-10 text-center text-gray-500">No External Panels are currently available.</div>
          ) : (
            <div className="bg-white rounded-2xl border border-gray-200 overflow-x-auto">
              <table className="w-full text-sm">
                <thead className="bg-gray-50 border-b border-gray-200"><tr>{["Student", "Roll No.", "Department", "Programme", "Current Stage", "Action"].map((h) => <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>)}</tr></thead>
                <tbody>
                  {panels.map((p) => (
                    <tr key={p.cycle_id} className="border-b border-gray-50 last:border-0">
                      <td className="px-4 py-2.5 font-semibold text-gray-800">{p.student_name ?? "—"}</td>
                      <td className="px-4 py-2.5 text-gray-600">{p.student_roll ?? "—"}</td>
                      <td className="px-4 py-2.5">{p.department_name ?? "—"}</td>
                      <td className="px-4 py-2.5">{levelLabel(p.degree_level)}</td>
                      <td className="px-4 py-2.5"><ComprehensiveExamStatusBadge status={p.current_stage} label={PANEL_STAGE_LABELS[p.current_stage]} /></td>
                      <td className="px-4 py-2.5">
                        <button onClick={() => setOpenId(p.application_id)} className="flex items-center gap-1.5 px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]">
                          <Eye size={13} /> View Details
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}

      {openId && <DetailModal applicationId={openId} onClose={() => setOpenId(null)} />}
    </div>
  );
}
