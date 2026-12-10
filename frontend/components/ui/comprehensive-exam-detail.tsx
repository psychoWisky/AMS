"use client";
import { useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api, blobErrorMessage, viewFileInNewTab } from "@/services/api";
import { useRole, useUser } from "@/stores/auth.store";
import { toast } from "sonner";
import { Loader2, X, CheckCircle2, RotateCcw, Upload } from "lucide-react";
import {
  ApplicationDetail, ComprehensiveExamStatusBadge, apiErrorMessage, formatDate, formatDateTime,
  PanelDetail, PANEL_STAGE_LABELS, ExternalReportDetail, EXTERNAL_REPORT_STAGE_LABELS,
} from "@/components/ui/comprehensive-exam-parts";
import { ProposalTable, type ExaminerProposal } from "@/components/ui/external-examiner-parts";
import { isIncharge } from "@/lib/utils";

// ── Shared Detail modal (application + viva + internal report + external panel/report) ────

export function DetailModal({ applicationId, onClose }: { applicationId: string; onClose: () => void }) {
  const role = useRole();
  const user = useUser();
  const qc = useQueryClient();
  const [remark, setRemark] = useState("");
  const [showRevertFor, setShowRevertFor] = useState<null | { kind: "application" | "report"; id: string }>(null);
  const [vivaDate, setVivaDate] = useState("");

  const { data: detail, isLoading } = useQuery<ApplicationDetail>({
    queryKey: ["ams-comp-exam-detail", applicationId],
    queryFn: async () => (await api.get(`/comprehensive-exam/applications/${applicationId}`)).data,
  });

  function invalidate() {
    qc.invalidateQueries({ queryKey: ["ams-comp-exam-applications"] });
    qc.invalidateQueries({ queryKey: ["ams-comp-exam-detail", applicationId] });
  }

  const approveApp = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/applications/${applicationId}/approve`),
    onSuccess: () => { toast.success("Approved."); invalidate(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to approve.")),
  });
  const revertApp = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/applications/${applicationId}/revert`, { remark }),
    onSuccess: () => { toast.success("Reverted."); setShowRevertFor(null); setRemark(""); invalidate(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to revert.")),
  });
  const scheduleViva = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/applications/${applicationId}/viva`, { viva_date: new Date(vivaDate).toISOString() }),
    onSuccess: () => { toast.success("Viva scheduled."); setVivaDate(""); invalidate(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to schedule Viva.")),
  });
  const changeVivaDate = useMutation({
    mutationFn: (vivaId: string) => api.patch(`/comprehensive-exam/vivas/${vivaId}/date`, { viva_date: new Date(vivaDate).toISOString() }),
    onSuccess: () => { toast.success("Viva date updated."); setVivaDate(""); invalidate(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to update Viva date.")),
  });
  const recordResult = useMutation({
    mutationFn: (result: "satisfactory" | "unsatisfactory") => {
      const latestViva = detail?.vivas[detail.vivas.length - 1];
      return api.post(`/comprehensive-exam/vivas/${latestViva?.id}/result`, { result });
    },
    onSuccess: () => { toast.success("Result recorded."); invalidate(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to record result.")),
  });
  const submitReport = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/viva-reports/${detail?.latest_viva_report?.id}/submit`),
    onSuccess: () => { toast.success("Submitted."); invalidate(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to submit.")),
  });
  const signReport = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/viva-reports/${detail?.latest_viva_report?.id}/committee-sign`),
    onSuccess: () => { toast.success("Signed."); invalidate(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to sign.")),
  });
  const approveReport = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/viva-reports/${detail?.latest_viva_report?.id}/approve`),
    onSuccess: () => { toast.success("Approved."); invalidate(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to approve.")),
  });
  const revertReport = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/viva-reports/${detail?.latest_viva_report?.id}/revert`, { remark }),
    onSuccess: () => { toast.success("Reverted."); setShowRevertFor(null); setRemark(""); invalidate(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to revert.")),
  });

  async function viewDoc(path: string, label: string) {
    try {
      await viewFileInNewTab(path);
    } catch (e) {
      toast.error(await blobErrorMessage(e, `Could not open the ${label}.`));
    }
  }

  const isMA = role === "faculty" && detail?.ma_id === user?.id;
  // Approve/Revert only for whoever holds the current stage, so the buttons go once you have acted.
  const turn: Record<string, boolean> = { ma_pending: isMA, hod_pending: role === "hod", incharge_pending: isIncharge(role), dpgs_pending: role === "dpgs" };
  const myTurn = (status: string) => status in turn && (turn[status] || role === "super_admin");
  const latestViva = detail?.vivas[detail.vivas.length - 1];

  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4" onClick={onClose}>
      <div className="bg-white rounded-2xl max-w-3xl w-full max-h-[90vh] overflow-y-auto p-6 space-y-5" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-center justify-between">
          <h2 className="text-xl font-bold text-gray-900">APPLICATION FOR HOLDING COMPREHENSIVE EXAMINATION</h2>
          <button onClick={onClose} aria-label="Close"><X size={20} className="text-gray-400 hover:text-gray-700" /></button>
        </div>

        {isLoading || !detail ? (
          <div className="flex justify-center py-16"><Loader2 className="animate-spin text-gray-600" /></div>
        ) : (
          <div className="space-y-6">
            {/* Application */}
            <div className="bg-gray-50 rounded-xl p-4 space-y-2">
              <div className="flex items-center justify-between">
                <p className="font-semibold text-gray-800">Application — {detail.degree_level}</p>
                <ComprehensiveExamStatusBadge status={detail.status} />
              </div>
              <p className="text-sm text-gray-600">Major: {detail.major_credits_completed}/{detail.major_credits_required} credits · Minor: {detail.minor_credits_completed}/{detail.minor_credits_required} credits</p>
              {detail.receipt_filename && (
                <p className="text-sm text-gray-600">Payment Receipt: {detail.receipt_filename}{" "}
                  <button onClick={() => viewDoc(`/comprehensive-exam/applications/${applicationId}/receipt`, "payment receipt")} className="ml-1 text-[#0D6E6E] font-semibold hover:underline">View</button>
                </p>
              )}
              {detail.status === "reverted" && detail.revert_remark && <p className="text-sm text-red-600">Revert remark: {detail.revert_remark}</p>}
              <div className="flex flex-wrap gap-2 pt-2">
                <button onClick={() => viewDoc(`/comprehensive-exam/applications/${detail.id}/document`, "application")} className="px-3 py-1.5 border border-gray-200 rounded-lg text-xs font-semibold hover:bg-gray-50">View / Print</button>
                {myTurn(detail.status) && (
                  <>
                    <button onClick={() => approveApp.mutate()} disabled={approveApp.isPending} className="flex items-center gap-1 px-3 py-1.5 bg-green-600 text-white rounded-lg text-xs font-semibold hover:bg-green-700 disabled:opacity-50"><CheckCircle2 size={13} /> Approve</button>
                    <button onClick={() => setShowRevertFor({ kind: "application", id: detail.id })} className="flex items-center gap-1 px-3 py-1.5 border border-red-300 text-red-700 rounded-lg text-xs font-semibold hover:bg-red-50"><RotateCcw size={13} /> Revert</button>
                  </>
                )}
              </div>
            </div>

            {/* Viva */}
            {detail.status === "approved" && (
              <div className="bg-gray-50 rounded-xl p-4 space-y-2">
                <p className="font-semibold text-gray-800">Viva</p>
                {detail.vivas.map((v) => (
                  <p key={v.id} className="text-sm text-gray-600">Attempt {v.attempt_number}: {formatDate(v.viva_date)} — {v.result}</p>
                ))}
                {(role === "hod" || role === "super_admin") && (!latestViva || latestViva.result === "unsatisfactory") && (
                  <div className="flex items-center gap-2 pt-2">
                    <input type="datetime-local" value={vivaDate} onChange={(e) => setVivaDate(e.target.value)} className="border border-gray-300 rounded-lg px-2 py-1.5 text-sm" />
                    <button onClick={() => scheduleViva.mutate()} disabled={!vivaDate || scheduleViva.isPending} className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F] disabled:opacity-50">Schedule Viva</button>
                  </div>
                )}
                {role === "super_admin" && latestViva && latestViva.result === "pending" && (
                  <div className="flex items-center gap-2 pt-2">
                    <input type="datetime-local" value={vivaDate} onChange={(e) => setVivaDate(e.target.value)} className="border border-gray-300 rounded-lg px-2 py-1.5 text-sm" />
                    <button onClick={() => changeVivaDate.mutate(latestViva.id)} disabled={!vivaDate || changeVivaDate.isPending} className="px-3 py-1.5 bg-amber-600 text-white rounded-lg text-xs font-semibold hover:bg-amber-700 disabled:opacity-50">Change Viva Date</button>
                  </div>
                )}
                {isMA && latestViva && latestViva.result === "pending" && (
                  <div className="flex gap-2 pt-2">
                    <button onClick={() => recordResult.mutate("satisfactory")} disabled={recordResult.isPending} className="px-3 py-1.5 bg-green-600 text-white rounded-lg text-xs font-semibold hover:bg-green-700 disabled:opacity-50">Satisfactory</button>
                    <button onClick={() => recordResult.mutate("unsatisfactory")} disabled={recordResult.isPending} className="px-3 py-1.5 bg-red-600 text-white rounded-lg text-xs font-semibold hover:bg-red-700 disabled:opacity-50">Unsatisfactory</button>
                  </div>
                )}
              </div>
            )}

            {/* Internal Viva Report */}
            {detail.latest_viva_report && (
              <div className="bg-gray-50 rounded-xl p-4 space-y-2">
                <div className="flex items-center justify-between">
                  <p className="font-semibold text-gray-800">Internal Viva Report</p>
                  <ComprehensiveExamStatusBadge status={detail.latest_viva_report.status} />
                </div>
                <div className="flex flex-wrap gap-2">
                  <button onClick={() => viewDoc(`/comprehensive-exam/viva-reports/${detail.latest_viva_report!.id}/document`, "Viva Report")} className="px-3 py-1.5 border border-gray-200 rounded-lg text-xs font-semibold hover:bg-gray-50">View / Print</button>
                  {isMA && detail.latest_viva_report.status === "generated" && (
                    <button onClick={() => submitReport.mutate()} disabled={submitReport.isPending} className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F] disabled:opacity-50">Submit</button>
                  )}
                  {role === "faculty" && !isMA && detail.latest_viva_report.status === "committee_pending" && detail.latest_viva_report.signatures.some((s) => s.faculty_id === user?.id && s.status === "pending") && (
                    <button onClick={() => signReport.mutate()} disabled={signReport.isPending} className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F] disabled:opacity-50">Sign</button>
                  )}
                  {myTurn(detail.latest_viva_report.status) && (
                    <>
                      <button onClick={() => approveReport.mutate()} disabled={approveReport.isPending} className="flex items-center gap-1 px-3 py-1.5 bg-green-600 text-white rounded-lg text-xs font-semibold hover:bg-green-700 disabled:opacity-50"><CheckCircle2 size={13} /> Approve</button>
                      <button onClick={() => setShowRevertFor({ kind: "report", id: detail.latest_viva_report!.id })} className="flex items-center gap-1 px-3 py-1.5 border border-red-300 text-red-700 rounded-lg text-xs font-semibold hover:bg-red-50"><RotateCcw size={13} /> Revert</button>
                    </>
                  )}
                </div>
              </div>
            )}

            {/* PhD External Panel + External Viva Report */}
            {detail.degree_level === "PhD" && detail.latest_viva_report?.status === "approved" && (
              <ExternalPanelSection
                applicationId={detail.id} isMA={isMA} role={role} userId={user?.id}
                externalPanel={detail.external_panel} externalReport={detail.external_viva_report}
                onChanged={invalidate} viewDoc={viewDoc}
              />
            )}
          </div>
        )}

        {showRevertFor && (
          <div className="border-t border-gray-100 pt-4 space-y-3">
            <h3 className="text-base font-bold text-gray-900">Revert</h3>
            <textarea value={remark} onChange={(e) => setRemark(e.target.value)} rows={3} placeholder="A remark is required"
              className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-red-400" />
            <div className="flex gap-3">
              <button onClick={() => { setShowRevertFor(null); setRemark(""); }} className="px-4 py-2 border border-gray-200 rounded-xl text-sm font-semibold text-gray-700 hover:bg-gray-50">Cancel</button>
              <button
                onClick={() => {
                  if (!remark.trim()) { toast.error("A remark is required."); return; }
                  if (showRevertFor.kind === "application") revertApp.mutate();
                  else if (showRevertFor.kind === "report") revertReport.mutate();
                }}
                disabled={revertApp.isPending || revertReport.isPending}
                className="px-4 py-2 bg-red-600 text-white rounded-xl text-sm font-semibold hover:bg-red-700 disabled:opacity-50">
                Confirm Revert
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

// ── PhD External Panel + External Viva Report sub-section ─────────────────────────────────

function ExternalPanelSection({
  applicationId, isMA, role, userId, externalPanel, externalReport, onChanged, viewDoc,
}: {
  applicationId: string; isMA: boolean; role: string | null | undefined; userId: string | undefined;
  externalPanel: ApplicationDetail["external_panel"]; externalReport: ApplicationDetail["external_viva_report"];
  onChanged: () => void; viewDoc: (path: string, label: string) => void;
}) {
  const qc = useQueryClient();
  const [showPropose, setShowPropose] = useState(false);
  const [proposals, setProposals] = useState(Array.from({ length: 5 }, () => ({ name: "", specialization: "", designation: "", email: "", phone: "", institution: "" })));
  const [showRevertPanel, setShowRevertPanel] = useState(false);
  const [panelRemark, setPanelRemark] = useState("");
  const [vcPick, setVcPick] = useState<string | null>(null);

  const cycleId = externalPanel?.cycle_id ?? null;
  const panelKey = ["ams-comp-exam-panel", cycleId];
  const { data: panel } = useQuery<PanelDetail>({
    queryKey: panelKey,
    queryFn: async () => (await api.get(`/comprehensive-exam/external-panel/${cycleId}`)).data,
    enabled: !!cycleId,
  });

  function invalidatePanel() {
    qc.invalidateQueries({ queryKey: panelKey });
    qc.invalidateQueries({ queryKey: ["ams-comp-exam-panel-pending"] });
    onChanged();
  }

  const propose = useMutation({
    mutationFn: () => api.post("/comprehensive-exam/external-panel", { application_id: applicationId, proposals }),
    onSuccess: () => { toast.success("External Panel proposed."); setShowPropose(false); invalidatePanel(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to propose External Panel.")),
  });
  const approvePanel = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/external-panel/${cycleId}/approve`),
    onSuccess: () => { toast.success("Approved."); invalidatePanel(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to approve.")),
  });
  const revertPanel = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/external-panel/${cycleId}/revert`, { remark: panelRemark }),
    onSuccess: () => { toast.success("External Panel reverted."); setShowRevertPanel(false); setPanelRemark(""); invalidatePanel(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to revert.")),
  });
  const vcSelect = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/external-panel/${cycleId}/vc-selection`, { proposal_id: vcPick }),
    onSuccess: () => { toast.success("External Examiner selected and notified."); setVcPick(null); invalidatePanel(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to select the External Examiner.")),
  });

  function updateProposal(idx: number, field: string, value: string) {
    setProposals((prev) => prev.map((p, i) => (i === idx ? { ...p, [field]: value } : p)));
  }

  const canApproveHere =
    (panel?.current_stage === "hod" && role === "hod") ||
    (panel?.current_stage === "incharge_academic_cell" && isIncharge(role)) ||
    (panel?.current_stage === "dpgs" && role === "dpgs");
  const canRevertHere = canApproveHere || (panel?.current_stage === "vc" && role === "vice_chancellor");
  const isVcTurn = panel?.current_stage === "vc" && role === "vice_chancellor";
  const selectedExaminer = panel?.proposals.find((p) => p.id === panel.selected_proposal_id) ?? null;
  const asExaminerProposals: ExaminerProposal[] = (panel?.proposals ?? []).map((p) => ({ ...p, is_reused_examiner: false, edited: false }));

  return (
    <div className="bg-gray-50 rounded-xl p-4 space-y-3">
      <div className="flex items-center justify-between">
        <p className="font-semibold text-gray-800">PhD External Examiner Panel</p>
        {panel && (
          <ComprehensiveExamStatusBadge
            status={panel.status === "reverted" ? "reverted" : (panel.current_stage ?? "approved")}
            label={panel.status === "reverted" ? "Reverted" : PANEL_STAGE_LABELS[panel.current_stage ?? "approved"]}
          />
        )}
      </div>

      {!externalPanel && isMA && (
        <button onClick={() => setShowPropose(true)} className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]">Propose 5 External Examiners</button>
      )}
      {externalPanel && !cycleId && (
        <p className="text-sm text-gray-500">External Panel status: {externalPanel.selection_status}.</p>
      )}

      {panel && (
        <div className="space-y-3">
          {panel.status === "reverted" && panel.revert_remark && (
            <p className="text-sm text-red-600">Revert remark: {panel.revert_remark}</p>
          )}
          {isMA && panel.status === "reverted" && (
            <button onClick={() => setShowPropose(true)} className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]">Propose a New Panel</button>
          )}

          <ProposalTable proposals={asExaminerProposals} selectable={isVcTurn} selected={vcPick ? new Set([vcPick]) : new Set()} onToggle={(id) => setVcPick(id)} maxSelectable={panel.required_selection_count} />

          {isVcTurn && (
            <div className="flex items-center gap-3">
              <p className="text-xs text-gray-500">{vcPick ? 1 : 0} of {panel.required_selection_count} selected.</p>
              <button onClick={() => vcSelect.mutate()} disabled={!vcPick || vcSelect.isPending} className="flex items-center gap-1 px-3 py-1.5 bg-green-600 text-white rounded-lg text-xs font-semibold hover:bg-green-700 disabled:opacity-50">
                <CheckCircle2 size={13} /> {vcSelect.isPending ? "Confirming…" : "Confirm Selection"}
              </button>
            </div>
          )}

          {selectedExaminer && (
            <div className="bg-green-50 border border-green-200 rounded-xl p-3 space-y-1">
              <p className="text-sm font-semibold text-green-800">External Examiner Selected</p>
              <p className="text-sm text-gray-700">{selectedExaminer.name} — {selectedExaminer.designation}, {selectedExaminer.institution}</p>
              <p className="text-xs text-gray-500">{selectedExaminer.email} · {selectedExaminer.phone}</p>
              <p className="text-xs text-gray-500">{panel.email_sent_at ? `Notification email sent ${formatDate(panel.email_sent_at)}.` : "Notification email queued."}</p>
            </div>
          )}

          {canApproveHere && (
            <div className="flex gap-2">
              <button onClick={() => approvePanel.mutate()} disabled={approvePanel.isPending} className="flex items-center gap-1 px-3 py-1.5 bg-green-600 text-white rounded-lg text-xs font-semibold hover:bg-green-700 disabled:opacity-50"><CheckCircle2 size={13} /> Approve</button>
              <button onClick={() => setShowRevertPanel(true)} className="flex items-center gap-1 px-3 py-1.5 border border-red-300 text-red-700 rounded-lg text-xs font-semibold hover:bg-red-50"><RotateCcw size={13} /> Revert</button>
            </div>
          )}
          {!canApproveHere && canRevertHere && (
            <button onClick={() => setShowRevertPanel(true)} className="flex items-center gap-1 px-3 py-1.5 border border-red-300 text-red-700 rounded-lg text-xs font-semibold hover:bg-red-50"><RotateCcw size={13} /> Revert</button>
          )}

          {showRevertPanel && (
            <div className="border-t border-gray-200 pt-3 space-y-2">
              <textarea value={panelRemark} onChange={(e) => setPanelRemark(e.target.value)} rows={2} placeholder="A remark is required"
                className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-red-400" />
              <div className="flex gap-2">
                <button onClick={() => { setShowRevertPanel(false); setPanelRemark(""); }} className="px-3 py-1.5 border border-gray-200 rounded-lg text-xs font-semibold text-gray-700 hover:bg-gray-50">Cancel</button>
                <button
                  onClick={() => { if (!panelRemark.trim()) { toast.error("A remark is required."); return; } revertPanel.mutate(); }}
                  disabled={revertPanel.isPending}
                  className="px-3 py-1.5 bg-red-600 text-white rounded-lg text-xs font-semibold hover:bg-red-700 disabled:opacity-50">
                  Confirm Revert
                </button>
              </div>
            </div>
          )}
        </div>
      )}

      {(selectedExaminer || panel?.vc_selection_completed) && (
        <ExternalReportWorkflow
          applicationId={applicationId} isMA={isMA} role={role} userId={userId}
          report={externalReport} onChanged={onChanged} viewDoc={viewDoc}
        />
      )}

      {showPropose && (
        <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-[60] p-4" onClick={() => setShowPropose(false)}>
          <div className="bg-white rounded-2xl max-w-2xl w-full max-h-[85vh] overflow-y-auto p-6 space-y-4" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between">
              <h3 className="text-lg font-bold text-gray-900">Propose 5 External Examiners</h3>
              <button onClick={() => setShowPropose(false)} aria-label="Close"><X size={20} className="text-gray-400 hover:text-gray-700" /></button>
            </div>
            {proposals.map((p, idx) => (
              <div key={idx} className="border border-gray-200 rounded-xl p-3 grid grid-cols-2 gap-2">
                <p className="col-span-2 text-xs font-semibold text-gray-500">Examiner {idx + 1}</p>
                {(["name", "specialization", "designation", "email", "phone", "institution"] as const).map((field) => (
                  <input key={field} placeholder={field[0].toUpperCase() + field.slice(1)} value={p[field]}
                    onChange={(e) => updateProposal(idx, field, e.target.value)}
                    className="border border-gray-300 rounded-lg px-2 py-1.5 text-sm" />
                ))}
              </div>
            ))}
            <div className="flex justify-end gap-3">
              <button onClick={() => setShowPropose(false)} className="px-4 py-2 border border-gray-200 rounded-xl text-sm font-semibold text-gray-700 hover:bg-gray-50">Cancel</button>
              <button onClick={() => propose.mutate()} disabled={propose.isPending} className="px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-50">
                {propose.isPending ? "Submitting…" : "Submit Panel"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

// ── External Viva Report (physically-signed PDF): upload -> submit -> Committee -> HOD ─────
// -> Incharge -> DPGS -> Approved. Every stage is a plain Approve/Revert workflow record — the
// physical signatures already exist inside the uploaded PDF; AMS never captures an electronic
// signature, OTP, or any signing payload at any of these stages.

function ExternalReportWorkflow({
  applicationId, isMA, role, userId, report, onChanged, viewDoc,
}: {
  applicationId: string; isMA: boolean; role: string | null | undefined; userId: string | undefined;
  report: ExternalReportDetail | null; onChanged: () => void; viewDoc: (path: string, label: string) => void;
}) {
  const [showRevert, setShowRevert] = useState(false);
  const [remark, setRemark] = useState("");

  const submit = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/external-viva-reports/${report?.id}/submit`),
    onSuccess: () => { toast.success("Submitted for approval."); onChanged(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to submit.")),
  });
  const committeeApprove = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/external-viva-reports/${report?.id}/committee-sign`),
    onSuccess: () => { toast.success("Approved."); onChanged(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to approve.")),
  });
  const approve = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/external-viva-reports/${report?.id}/approve`),
    onSuccess: () => { toast.success("Approved."); onChanged(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to approve.")),
  });
  const revert = useMutation({
    mutationFn: () => api.post(`/comprehensive-exam/external-viva-reports/${report?.id}/revert`, { remark }),
    onSuccess: () => { toast.success("Reverted."); setShowRevert(false); setRemark(""); onChanged(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to revert.")),
  });

  const mySignature = report?.signatures.find((s) => s.faculty_id === userId);
  const canApproveCommittee = report?.status === "committee_pending" && mySignature?.status === "pending";
  const canRevertCommittee = report?.status === "committee_pending" && !!mySignature;
  const canApproveStage =
    (report?.status === "hod_pending" && role === "hod") ||
    (report?.status === "incharge_pending" && isIncharge(role)) ||
    (report?.status === "dpgs_pending" && role === "dpgs");
  const canRevertStage = canApproveStage;

  // Approval history — a plain audit trail of Approve/Revert events, never an electronic
  // signature record (no signature payload/OTP exists anywhere in this model).
  const history: { label: string; at: string | null }[] = report ? [
    { label: "Uploaded by Major Advisor", at: report.uploaded_at },
    ...(report.submitted_at ? [{ label: "Submitted by Major Advisor", at: report.submitted_at }] : []),
    ...report.signatures.filter((s) => s.status === "signed").map((s) => ({ label: `Advisory Committee (${s.role_snapshot.replace(/_/g, " ")}) approved`, at: s.signed_at })),
    ...(report.hod_approved ? [{ label: "HOD approved", at: report.hod_approved_at }] : []),
    ...(report.incharge_approved ? [{ label: "Incharge Academic Cell approved", at: report.incharge_approved_at }] : []),
    ...(report.dpgs_approved ? [{ label: "DPGS approved — Final", at: report.dpgs_approved_at }] : []),
    ...(report.status === "reverted" ? [{ label: `Reverted${report.revert_remark ? ` — Reason: ${report.revert_remark}` : ""}`, at: report.reverted_at }] : []),
  ] : [];

  return (
    <div className="border-t border-gray-200 pt-3 space-y-3">
      <div className="flex items-center justify-between">
        <p className="text-sm font-semibold text-gray-700">External Viva Report{report ? ` (v${report.version_number})` : ""}</p>
        {report && <ComprehensiveExamStatusBadge status={report.status} label={EXTERNAL_REPORT_STAGE_LABELS[report.status]} />}
      </div>

      {isMA && (
        <button onClick={() => viewDoc(`/comprehensive-exam/applications/${applicationId}/external-viva-report/blank-document`, "blank External Viva Report")} className="px-3 py-1.5 border border-gray-200 rounded-lg text-xs font-semibold hover:bg-gray-50">
          Generate / Print Report for Signatures
        </button>
      )}

      {report && (
        <div className="space-y-2">
          <button onClick={() => viewDoc(`/comprehensive-exam/external-viva-reports/${report.id}/document`, "External Viva Report")} className="px-3 py-1.5 border border-gray-200 rounded-lg text-xs font-semibold hover:bg-gray-50">
            View / Print Uploaded Signed Report
          </button>

          {report.status === "reverted" && report.revert_remark && (
            <p className="text-sm text-red-600">Revert remark: {report.revert_remark}</p>
          )}

          {isMA && report.status === "uploaded" && (
            <button onClick={() => submit.mutate()} disabled={submit.isPending} className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F] disabled:opacity-50">
              {submit.isPending ? "Submitting…" : "Submit for Approval"}
            </button>
          )}

          {(canApproveCommittee || canApproveStage) && (
            <div className="flex gap-2">
              <button
                onClick={() => (canApproveCommittee ? committeeApprove.mutate() : approve.mutate())}
                disabled={committeeApprove.isPending || approve.isPending}
                className="flex items-center gap-1 px-3 py-1.5 bg-green-600 text-white rounded-lg text-xs font-semibold hover:bg-green-700 disabled:opacity-50">
                <CheckCircle2 size={13} /> Approve
              </button>
              <button onClick={() => setShowRevert(true)} className="flex items-center gap-1 px-3 py-1.5 border border-red-300 text-red-700 rounded-lg text-xs font-semibold hover:bg-red-50">
                <RotateCcw size={13} /> Revert
              </button>
            </div>
          )}
          {!canApproveCommittee && !canApproveStage && (canRevertCommittee || canRevertStage) && (
            <button onClick={() => setShowRevert(true)} className="flex items-center gap-1 px-3 py-1.5 border border-red-300 text-red-700 rounded-lg text-xs font-semibold hover:bg-red-50">
              <RotateCcw size={13} /> Revert
            </button>
          )}

          {showRevert && (
            <div className="space-y-2">
              <textarea value={remark} onChange={(e) => setRemark(e.target.value)} rows={2} placeholder="Reason for Revert (required)"
                className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-red-400" />
              <div className="flex gap-2">
                <button onClick={() => { setShowRevert(false); setRemark(""); }} className="px-3 py-1.5 border border-gray-200 rounded-lg text-xs font-semibold text-gray-700 hover:bg-gray-50">Cancel</button>
                <button
                  onClick={() => { if (!remark.trim()) { toast.error("A remark is required."); return; } revert.mutate(); }}
                  disabled={revert.isPending}
                  className="px-3 py-1.5 bg-red-600 text-white rounded-lg text-xs font-semibold hover:bg-red-700 disabled:opacity-50">
                  Confirm Revert
                </button>
              </div>
            </div>
          )}

          {history.length > 0 && (
            <div className="pt-2 space-y-1">
              <p className="text-xs font-semibold text-gray-500 uppercase">Approval History</p>
              {history.map((h, i) => (
                <p key={i} className="text-xs text-gray-600">{h.label} — {formatDateTime(h.at)}</p>
              ))}
            </div>
          )}
        </div>
      )}

      {isMA && (!report || report.status === "reverted") && (
        <UploadSignedReport applicationId={applicationId} onUploaded={onChanged} />
      )}
    </div>
  );
}

function UploadSignedReport({ applicationId, onUploaded }: { applicationId: string; onUploaded: () => void }) {
  const [file, setFile] = useState<File | null>(null);
  const upload = useMutation({
    mutationFn: () => {
      const fd = new FormData();
      fd.append("file", file as File);
      return api.post(`/comprehensive-exam/applications/${applicationId}/external-viva-report/upload`, fd, { headers: { "Content-Type": "multipart/form-data" } });
    },
    onSuccess: () => { toast.success("Signed report uploaded."); setFile(null); onUploaded(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Failed to upload signed report.")),
  });
  return (
    <div className="flex items-center gap-2">
      <input type="file" accept=".pdf" onChange={(e) => setFile(e.target.files?.[0] ?? null)} className="text-xs" />
      <button onClick={() => upload.mutate()} disabled={!file || upload.isPending} className="flex items-center gap-1 px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F] disabled:opacity-50">
        <Upload size={13} /> {upload.isPending ? "Uploading…" : "Upload Signed Report"}
      </button>
    </div>
  );
}
