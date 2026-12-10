"use client";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Eye, Loader2 } from "lucide-react";
import { api } from "@/services/api";
import { ComprehensiveExamStatusBadge, PANEL_STAGE_LABELS, type PanelPendingRow } from "@/components/ui/comprehensive-exam-parts";
import { DetailModal } from "@/components/ui/comprehensive-exam-detail";

interface EligibleRow { application_id: string; student_name: string | null; student_roll: string | null; panel_status: string | null }

export type PanelTabMode = "propose" | "approve";

// Comprehensive Examination's PhD external examiner panel, listed beside the Thesis one. View Details opens the same
// panel screen the Comprehensive page uses (propose / approve / VC selection / External Viva Report), so nothing is duplicated.
export function ComprehensivePanelTab({ mode }: { mode: PanelTabMode }) {
  const [openId, setOpenId] = useState<string | null>(null);
  const { data: rows = [], isLoading } = useQuery<(PanelPendingRow & Partial<EligibleRow>)[]>({
    queryKey: ["ams-comp-exam-panel-tab", mode],
    queryFn: async () => {
      if (mode === "approve") return (await api.get("/comprehensive-exam/external-panel/pending-approvals")).data;
      const eligible: EligibleRow[] = (await api.get("/comprehensive-exam/external-panel/eligible")).data;
      return eligible.map((e) => ({ ...e, cycle_id: e.application_id, department_name: null, degree_level: "PhD", current_stage: e.panel_status ?? "draft", submitted_at: null }) as PanelPendingRow & EligibleRow);
    },
  });
  return (
    <div className="space-y-3">
      <p className="text-sm text-gray-600">{mode === "approve" ? "PhD Comprehensive Examination external examiner panels waiting for you." : "PhD students ready for a Comprehensive Examination external examiner panel."}</p>
      {isLoading ? <div className="flex justify-center py-10"><Loader2 className="animate-spin text-gray-600" /></div> : rows.length === 0 ? (
        <div className="bg-white rounded-2xl border border-gray-200 p-10 text-center text-gray-500">Nothing here right now.</div>
      ) : (
        <div className="bg-white rounded-2xl border border-gray-200 overflow-x-auto">
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-b border-gray-200"><tr>{["Student", "Roll No.", "Stage", "Action"].map((h) => <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>)}</tr></thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.cycle_id} className="border-b border-gray-50 last:border-0">
                  <td className="px-4 py-2.5 font-semibold text-gray-800">{r.student_name ?? "—"}</td>
                  <td className="px-4 py-2.5 text-gray-600">{r.student_roll ?? "—"}</td>
                  <td className="px-4 py-2.5"><ComprehensiveExamStatusBadge status={r.current_stage} label={PANEL_STAGE_LABELS[r.current_stage] ?? (mode === "propose" && (r.current_stage as string) === "draft" ? "Not proposed yet" : undefined)} /></td>
                  <td className="px-4 py-2.5">
                    <button onClick={() => setOpenId(r.application_id)} className="flex items-center gap-1.5 px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]"><Eye size={13} /> View Details</button>
                  </td>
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
