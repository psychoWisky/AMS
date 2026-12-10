"use client";
import { levelLabel } from "@/lib/utils";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Eye, Loader2 } from "lucide-react";
import { api } from "@/services/api";
import { ComprehensiveExamStatusBadge, PANEL_STAGE_LABELS, type PanelPendingRow } from "@/components/ui/comprehensive-exam-parts";
import { DetailModal } from "@/components/ui/comprehensive-exam-detail";
import { PanelProposalForm } from "@/components/ui/comprehensive-panel-form";

interface MineRow { application_id: string; student_name: string | null; student_roll: string | null; status: string; status_label: string; can_propose: boolean }

export type PanelTabMode = "propose" | "approve";

const BADGE: Record<string, string> = { approved: "bg-green-100 text-green-700", pending: "bg-amber-100 text-amber-800", reverted: "bg-red-100 text-red-700" };

// Comprehensive Examination's PhD external examiner panel, laid out like the Thesis side: "Your students" table, then the proposal form.
// View opens the same panel screen the Comprehensive page uses (approve / revert / VC selection / External Viva Report).
export function ComprehensivePanelTab({ mode }: { mode: PanelTabMode }) {
  return mode === "propose" ? <ProposeView /> : <ApproveView />;
}

function ProposeView() {
  const [openId, setOpenId] = useState<string | null>(null);
  const [appId, setAppId] = useState("");
  const { data: rows = [], isLoading } = useQuery<MineRow[]>({
    queryKey: ["ams-comp-exam-panel-mine"],
    queryFn: async () => (await api.get("/comprehensive-exam/external-panel/mine")).data,
  });
  const choices = rows.filter((r) => r.can_propose);
  return (
    <div className="max-w-5xl space-y-6">
      <p className="text-gray-700 text-base">Propose 5 External Examiners for a PhD student&apos;s Comprehensive Examination, as their Major Advisor.</p>
      <section className="space-y-2">
        <h2 className="text-lg font-bold text-gray-900">Your students</h2>
        {isLoading ? <Loader2 className="animate-spin text-gray-500" /> : rows.length === 0 ? (
          <p className="text-sm text-gray-600">You have no PhD Comprehensive Examination applications yet.</p>
        ) : (
          <div className="bg-white rounded-2xl border border-gray-200 overflow-x-auto">
            <table className="w-full text-sm">
              <thead className="bg-gray-50 border-b border-gray-200"><tr>{["Student", "Roll No.", "Status", ""].map((h) => <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>)}</tr></thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.application_id} className="border-b border-gray-50 last:border-0">
                    <td className="px-4 py-2.5 font-semibold text-gray-800">{r.student_name ?? "—"}</td>
                    <td className="px-4 py-2.5 text-gray-600">{r.student_roll ?? "—"}</td>
                    <td className="px-4 py-2.5"><span className={`px-2.5 py-1 rounded-full text-sm font-semibold ${BADGE[r.status] ?? "bg-gray-100 text-gray-700"}`}>{r.status_label}</span></td>
                    <td className="px-4 py-2.5"><button onClick={() => setOpenId(r.application_id)} className="flex items-center gap-1.5 px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]"><Eye size={13} /> View</button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
      <section className="bg-white rounded-2xl border border-gray-200 p-5 space-y-4">
        <h2 className="text-lg font-bold text-gray-900">Propose examiners for a new student</h2>
        <div>
          <label className="block text-sm font-semibold text-gray-700 mb-1">Student</label>
          <select value={appId} onChange={(e) => setAppId(e.target.value)} className="w-full md:w-96 border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
            <option value="">Select a student…</option>
            {choices.map((c) => <option key={c.application_id} value={c.application_id}>{c.student_name} ({c.student_roll})</option>)}
          </select>
          {choices.length === 0 && <p className="text-xs text-gray-500 mt-1">No student is ready yet: the first Internal Viva Report must be fully approved, and no panel may be under approval or approved.</p>}
        </div>
        {appId && <PanelProposalForm key={appId} applicationId={appId} onDone={() => setAppId("")} />}
      </section>
      {openId && <DetailModal applicationId={openId} onClose={() => setOpenId(null)} />}
    </div>
  );
}

function ApproveView() {
  const [openId, setOpenId] = useState<string | null>(null);
  const [scope, setScope] = useState<"pending" | "completed">("pending");
  const { data: rows = [], isLoading } = useQuery<PanelPendingRow[]>({
    queryKey: ["ams-comp-exam-panel-pending", scope],
    queryFn: async () => (await api.get(scope === "completed" ? "/comprehensive-exam/external-panel/completed" : "/comprehensive-exam/external-panel/pending-approvals")).data,
  });
  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-3">
        <p className="text-gray-700 text-base">PhD Comprehensive Examination External Examiner panels.</p>
        <div className="flex gap-1 bg-gray-100 rounded-xl p-1">
          {(["pending", "completed"] as const).map((k) => (
            <button key={k} onClick={() => setScope(k)} className={`px-3 py-1.5 rounded-lg text-sm font-semibold capitalize ${scope === k ? "bg-white text-[#0D6E6E] shadow-sm" : "text-gray-600"}`}>{k}</button>
          ))}
        </div>
      </div>
      {isLoading ? <div className="flex justify-center py-10"><Loader2 className="animate-spin text-gray-600" /></div> : rows.length === 0 ? (
        <div className="bg-white rounded-2xl border border-gray-200 p-10 text-center text-gray-500">{scope === "pending" ? "No External Examiner panels are waiting for you right now." : "No completed External Examiner panels yet."}</div>
      ) : (
        <div className="bg-white rounded-2xl border border-gray-200 overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-b border-gray-200"><tr>{["Student", "Roll No.", "Department", "Programme", "Stage", ""].map((h) => <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>)}</tr></thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.cycle_id} className="border-b border-gray-50 last:border-0">
                  <td className="px-4 py-2.5 font-semibold text-gray-800">{r.student_name ?? "—"}</td>
                  <td className="px-4 py-2.5 text-gray-600">{r.student_roll ?? "—"}</td>
                  <td className="px-4 py-2.5">{r.department_name ?? "—"}</td>
                  <td className="px-4 py-2.5">{levelLabel(r.degree_level)}</td>
                  <td className="px-4 py-2.5"><ComprehensiveExamStatusBadge status={r.current_stage} label={PANEL_STAGE_LABELS[r.current_stage]} /></td>
                  <td className="px-4 py-2.5"><button onClick={() => setOpenId(r.application_id)} className="flex items-center gap-1.5 px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]"><Eye size={13} /> {scope === "pending" ? "Review" : "View"}</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {openId && <DetailModal applicationId={openId} onClose={() => setOpenId(null)} />}
    </div>
  );
}

export function ThesisComprehensiveTabs({ tab, onChange }: { tab: "thesis" | "comprehensive"; onChange: (t: "thesis" | "comprehensive") => void }) {
  return (
    <div className="flex gap-2 border-b border-gray-200">
      {(["thesis", "comprehensive"] as const).map((t) => (
        <button key={t} onClick={() => onChange(t)}
          className={`px-4 py-2 text-sm font-semibold -mb-px border-b-2 ${tab === t ? "border-[#0D6E6E] text-[#0D6E6E]" : "border-transparent text-gray-600 hover:text-[#0D6E6E]"}`}>
          {t === "thesis" ? "Thesis" : "Comprehensive"}
        </button>
      ))}
    </div>
  );
}
