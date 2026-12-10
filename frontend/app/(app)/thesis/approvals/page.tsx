"use client";
import { useEffect, useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api, blobErrorMessage, viewFileInNewTab } from "@/services/api";
import { toast } from "sonner";
import { useRole } from "@/stores/auth.store";
import { ClipboardCheck, Loader2, CheckCircle2, RotateCcw, X, Upload } from "lucide-react";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { EvaluationFormModal, openThesisDocument } from "@/components/ui/thesis-evaluation";
import {
  ExternalReportTable, type ExternalReportRow, RevertNotice, SignatureTable, StageTimeline, StudentInfoCard, ThesisStatusBadge,
  STUDENT_DOCUMENT_LABELS, FINAL_DOCUMENT_LABELS, apiErrorMessage, formatDateTime, type ThesisDetail,
} from "@/components/ui/thesis-parts";

// Approver inbox for Advisory Committee members + Major Advisor (Faculty/HOD) / HOD / Librarian / Incharge Academic Cell / DPGS —
// split into Initial Thesis / Final Thesis by the filter buttons. Super Admin / Vice Chancellor get a read-only list of
// every submitted thesis (`/thesis/all`) through the same page.
// follows the PPW/Synopsis/External Examiner approvals-page pattern exactly. There is no student
// variant. DPGS appears here twice in the workflow (send-for-evaluation, then final approval of
// the external evaluation) — both surface through the same inbox, distinguished by `acting_as`.

interface PendingRow {
  thesis_id: string; thesis_type: "initial" | "final"; student_name: string; student_roll: string | null; degree_name: string | null;
  department_name: string | null; title: string | null; status: string; status_label: string;
  acting_as: string; cycle_number: number | null; submitted_at: string | null;
}

// Live, unsigned Annexure-V preview for the Librarian, fetched through the authorized API as a blob. `version` changes
// whenever the saved %, software, word count or original report changes, so the preview follows every Save/upload.
function LibraryReportPreview({ thesisId }: { thesisId: string }) {
  const [url, setUrl] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    let objectUrl: string | null = null;
    api.get(`/thesis/${thesisId}/library-plagiarism/preview`, { responseType: "blob" })
      .then((res) => { objectUrl = window.URL.createObjectURL(res.data); if (!cancelled) setUrl(objectUrl); })
      .catch(async (e) => { if (!cancelled) setError(await blobErrorMessage(e, "Could not load the preview.")); });
    return () => { cancelled = true; if (objectUrl) window.URL.revokeObjectURL(objectUrl); };
  }, [thesisId]);   // remounted via `key` when the saved values change
  return (
    <div className="space-y-1">
      <p className="text-xs font-semibold text-gray-600">Preview — Library Plagiarism Report (Annexure-V). It is signed and saved when you approve.</p>
      <div className="h-[70vh] bg-gray-100 rounded-xl overflow-hidden border border-gray-200">
        {error ? <p className="p-4 text-sm text-red-700">{error}</p>
          : !url ? <div className="h-full flex items-center justify-center"><Loader2 className="animate-spin text-gray-500" /></div>
          : <iframe src={url} title="Library Plagiarism Report preview" className="w-full h-full" />}
      </div>
    </div>
  );
}

export default function ThesisApprovalsPage() {
  const qc = useQueryClient();
  const role = useRole();
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [showRevert, setShowRevert] = useState(false);
  const [remark, setRemark] = useState("");
  const [libPercent, setLibPercent] = useState("");
  const [libSoftware, setLibSoftware] = useState("");
  const [libWords, setLibWords] = useState("");
  const [confirmApprove, setConfirmApprove] = useState(false);
  const [typeFilter, setTypeFilter] = useState<"initial" | "final">("initial");
  const [scope, setScope] = useState<"pending" | "all">("pending");   // "all" = every thesis I may view, including ones that already left my stage
  const oversight = role === "super_admin" || role === "vice_chancellor" || scope === "all";

  const { data: rows = [], isLoading } = useQuery<PendingRow[]>({
    queryKey: ["ams-thesis-pending", oversight],
    queryFn: async () => (await api.get(oversight ? "/thesis/all" : "/thesis/pending-approvals")).data,
  });
  const pending = rows.filter((r) => r.thesis_type === typeFilter);
  const typeLabel = typeFilter === "initial" ? "Initial Thesis" : "Final Thesis";
  const { data: detail } = useQuery<ThesisDetail>({
    queryKey: ["ams-thesis-detail-approver", selectedId],
    queryFn: async () => (await api.get(`/thesis/${selectedId}`)).data,
    enabled: !!selectedId,
  });

  function close() { setSelectedId(null); setShowRevert(false); setRemark(""); setLibPercent(""); setLibSoftware(""); setLibWords(""); }
  function done() {
    qc.invalidateQueries({ queryKey: ["ams-thesis-pending"] });
    qc.invalidateQueries({ queryKey: ["ams-thesis-detail-approver", selectedId] });
    setShowRevert(false);
  }

  const refreshDetail = () => { qc.invalidateQueries({ queryKey: ["ams-thesis-detail-approver", selectedId] }); qc.invalidateQueries({ queryKey: ["ams-thesis-pending"] }); };
  const [entering, setEntering] = useState<ExternalReportRow | null>(null);
  const sendForViva = useMutation({
    mutationFn: () => api.post(`/thesis/${selectedId}/send-for-viva`),
    onSuccess: () => { toast.success("Sent for Viva Voce to the Major Advisor, HOD and student."); refreshDetail(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not send for Viva Voce.")),
  });
  const createFinal = useMutation({
    mutationFn: () => api.post(`/thesis/${selectedId}/final-gradesheet`),
    onSuccess: () => { toast.success("Final gradesheet created and sent to DPGS."); refreshDetail(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not create the final gradesheet.")),
  });
  const approve = useMutation({
    mutationFn: () => api.post(`/thesis/${selectedId}/approval/approve`, {}),
    onSuccess: () => { toast.success("Approved."); setConfirmApprove(false); done(); },
    onError: (e) => { setConfirmApprove(false); toast.error(apiErrorMessage(e, "Approval failed.")); },
  });
  const revert = useMutation({
    mutationFn: () => api.post(`/thesis/${selectedId}/approval/revert`, { remark: remark.trim() }),
    onSuccess: () => { toast.success("Reverted to the student."); done(); setSelectedId(null); },
    onError: (e) => toast.error(apiErrorMessage(e, "Revert failed.")),
  });
  const generateCertificateI = useMutation({
    mutationFn: () => api.post(`/thesis/${selectedId}/certificate-i/generate`),
    onSuccess: () => { toast.success("Certificate I generated and signed."); qc.invalidateQueries({ queryKey: ["ams-thesis-detail-approver", selectedId] }); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not generate Certificate I.")),
  });
  const setLibraryPlagiarism = useMutation({
    mutationFn: () => api.patch(`/thesis/${selectedId}/library-plagiarism`, {
      plagiarism_library_percent: Number(libPercent), library_software_name: libSoftware, library_word_count: Number(libWords),
    }),
    onSuccess: () => { toast.success("Library plagiarism details saved."); qc.invalidateQueries({ queryKey: ["ams-thesis-detail-approver", selectedId] }); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not save the details.")),
  });
  const uploadLibraryReport = useMutation({
    mutationFn: (file: File) => {
      const fd = new FormData();
      fd.append("file", file);
      return api.post(`/thesis/${selectedId}/library-plagiarism/report`, fd, { headers: { "Content-Type": "multipart/form-data" } });
    },
    onSuccess: () => { toast.success("Library plagiarism report uploaded."); qc.invalidateQueries({ queryKey: ["ams-thesis-detail-approver", selectedId] }); },
    onError: (e) => toast.error(apiErrorMessage(e, "Only PDF files are accepted.")),
  });

  const stage = detail?.my_pending_stage ?? null;
  const isLibrarian = role === "librarian" && stage?.stage_type === "librarian";
  const isMajorAdvisorStage = stage?.stage_type === "major_advisor";
  const certificateIReady = !!detail?.documents.certificate_i_pg27;

  async function download(documentId: string) {
    try {
      await viewFileInNewTab(`/thesis/${selectedId}/documents/${documentId}/download`);
    } catch (e) {
      toast.error(await blobErrorMessage(e, "Could not open the document."));
    }
  }

  return (
    <div className="p-6 w-full space-y-6">
      <div>
        <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><ClipboardCheck size={24} className="text-[#0D6E6E]" />Thesis Approvals</h1>
        <p className="text-gray-600 text-base mt-1">{oversight ? "Every submitted thesis you may view (read-only)." : "Thesis applications awaiting your action in your current role."}</p>
        {role !== "super_admin" && role !== "vice_chancellor" && (
          <div className="flex gap-2 mt-3" role="tablist" aria-label="Thesis list scope">
            {([["pending", "Awaiting my action"], ["all", "All theses (view)"]] as const).map(([k, label]) => (
              <button key={k} role="tab" aria-selected={scope === k} onClick={() => setScope(k)}
                className={`px-4 py-2 rounded-xl text-sm font-semibold border ${scope === k ? "bg-[#0D6E6E] text-white border-[#0D6E6E]" : "border-gray-300 text-gray-700 hover:bg-gray-50"}`}>{label}</button>
            ))}
          </div>
        )}
      </div>

      <div className="flex gap-2" role="tablist">
        {(["initial", "final"] as const).map((t) => (
          <button key={t} role="tab" aria-selected={typeFilter === t} onClick={() => setTypeFilter(t)}
            className={`px-4 py-2 rounded-xl text-sm font-semibold border ${typeFilter === t ? "bg-[#0D6E6E] text-white border-[#0D6E6E]" : "border-gray-300 text-gray-700 hover:bg-gray-50"}`}>
            {t === "initial" ? "Initial Thesis" : "Final Thesis"} ({rows.filter((r) => r.thesis_type === t).length})
          </button>
        ))}
      </div>

      {isLoading ? (
        <div className="flex justify-center py-16"><Loader2 className="animate-spin text-gray-600" /></div>
      ) : pending.length === 0 ? (
        <div className="bg-white rounded-2xl border border-gray-200 p-12 text-center text-gray-500">{oversight ? `No submitted ${typeLabel} yet.` : `No ${typeLabel} pending your action right now.`}</div>
      ) : (
        <div className="bg-white rounded-2xl border border-gray-200 overflow-auto max-h-[65vh]">
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-b border-gray-200 sticky top-0 z-10">
              <tr>{["Student", "Roll No.", "Degree", "Department", oversight ? "Status" : "Your Stage", "Submitted", ""].map((h) => (
                <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-600">{h}</th>
              ))}</tr>
            </thead>
            <tbody>
              {pending.map((row) => (
                <tr key={row.thesis_id} className="border-b border-gray-50 last:border-0 hover:bg-gray-50/60">
                  <td className="px-4 py-2.5 font-semibold text-gray-800">{row.student_name}</td>
                  <td className="px-4 py-2.5 text-gray-600">{row.student_roll ?? "—"}</td>
                  <td className="px-4 py-2.5">{row.degree_name ?? "—"}</td>
                  <td className="px-4 py-2.5 text-gray-600">{row.department_name ?? "—"}</td>
                  <td className="px-4 py-2.5"><span className="px-2 py-0.5 rounded bg-amber-100 text-amber-700 text-xs font-semibold">{row.acting_as ?? row.status_label}</span></td>
                  <td className="px-4 py-2.5 text-gray-500">{formatDateTime(row.submitted_at)}</td>
                  <td className="px-4 py-2.5">
                    <button onClick={() => { setSelectedId(row.thesis_id); setShowRevert(false); }}
                      className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]">{oversight ? "View" : "Review"}</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {selectedId && detail && (
        <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-50 p-4" onClick={close}>
          <div className="bg-white rounded-2xl max-w-4xl w-full max-h-[90vh] overflow-y-auto p-6 space-y-4" onClick={(e) => e.stopPropagation()}>
            <div className="flex items-center justify-between gap-3">
              <h2 className="text-xl font-bold text-gray-900">{detail.student.name}&apos;s {detail.thesis_type === "final" ? "Final" : "Initial"} Thesis</h2>
              <div className="flex items-center gap-3">
                <ThesisStatusBadge status={detail.status} label={detail.status_label} />
                <button onClick={close} aria-label="Close" className="text-gray-400 hover:text-gray-700"><X size={20} /></button>
              </div>
            </div>

            <StudentInfoCard student={detail.student} />
            {detail.revert_info && <RevertNotice info={detail.revert_info} />}

            <div className="bg-white rounded-2xl border border-gray-200 p-5 space-y-1">
              <p className="text-sm font-semibold text-gray-700">Thesis Title</p>
              <p className="text-gray-900">{detail.title || "—"}</p>
              <div className="flex items-center gap-2 pt-2">
                {detail.documents.thesis_file && <button onClick={() => download(detail.documents.thesis_file!.id)} className="px-3 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] bg-white rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]">View Thesis File</button>}
                {detail.documents.plagiarism_student_report && <button onClick={() => download(detail.documents.plagiarism_student_report!.id)} className="px-3 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] bg-white rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]">View Student Plagiarism Report</button>}
              </div>
            </div>

            <div className="bg-white rounded-2xl border border-gray-200 p-5 space-y-2">
              <p className="text-sm font-semibold text-gray-700">Plagiarism by Student: {detail.plagiarism_student_percent ?? "—"}%</p>
              <p className="text-sm font-semibold text-gray-700">Plagiarism by Library: {detail.plagiarism_library_percent ?? "—"}%</p>
              {detail.library_software_name && (
                <p className="text-sm text-gray-700">Software: {detail.library_software_name} · Total words: {detail.library_word_count ?? "—"}</p>
              )}
              <div className="flex flex-wrap gap-2">
                {detail.documents.plagiarism_library_report && (
                  <button onClick={() => download(detail.documents.plagiarism_library_report!.id)} className="px-3 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] bg-white rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]">View Original Plagiarism Report</button>
                )}
                {detail.documents.plagiarism_library_avfu_report && (
                  <button onClick={() => download(detail.documents.plagiarism_library_avfu_report!.id)} className="px-3 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] bg-white rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]">View Library Plagiarism Report (Annexure-V)</button>
                )}
              </div>
              {isLibrarian && (
                <div className="border-t border-gray-100 pt-3 space-y-2">
                  <p className="text-xs font-semibold text-gray-600">
                    Librarian: check the thesis in the plagiarism software, upload its original report (PDF) and enter the results.
                    The AVFU Library Plagiarism Report (Annexure-V) is generated when you approve.
                  </p>
                  <div className="flex flex-wrap items-center gap-2">
                    <input type="number" min={0} max={100} placeholder="Similarity %" value={libPercent} onChange={(e) => setLibPercent(e.target.value)}
                      className="border border-gray-300 rounded-lg px-3 py-1.5 text-sm w-32" />
                    <input placeholder="Software name (e.g. Turnitin)" value={libSoftware} onChange={(e) => setLibSoftware(e.target.value)}
                      className="border border-gray-300 rounded-lg px-3 py-1.5 text-sm w-56" />
                    <input type="number" min={1} placeholder="Total word count" value={libWords} onChange={(e) => setLibWords(e.target.value)}
                      className="border border-gray-300 rounded-lg px-3 py-1.5 text-sm w-40" />
                    <button onClick={() => setLibraryPlagiarism.mutate()} disabled={!libPercent || !libSoftware.trim() || !libWords || setLibraryPlagiarism.isPending}
                      className="px-3 py-1.5 bg-gray-700 text-white rounded-lg text-xs font-semibold hover:bg-gray-800 disabled:opacity-50">Save</button>
                    <label className="flex items-center gap-1 px-3 py-1.5 border border-gray-300 rounded-lg text-xs font-semibold cursor-pointer hover:bg-gray-50">
                      <Upload size={12} /> Upload Original Report (PDF)
                      <input type="file" accept=".pdf,application/pdf" hidden onChange={(e) => e.target.files?.[0] && uploadLibraryReport.mutate(e.target.files[0])} />
                    </label>
                  </div>
                  <LibraryReportPreview thesisId={detail.id}
                    key={[detail.plagiarism_library_percent, detail.library_software_name, detail.library_word_count, detail.documents.plagiarism_library_report?.id].join("|")} />
                </div>
              )}
            </div>

            {STUDENT_DOCUMENT_LABELS && (
              <div className="bg-white rounded-2xl border border-gray-200 p-5">
                <p className="text-sm font-semibold text-gray-700 mb-2">Other Student Documents</p>
                <div className="flex flex-wrap gap-2">
                  {Object.entries(detail.thesis_type === "final" ? FINAL_DOCUMENT_LABELS : STUDENT_DOCUMENT_LABELS).filter(([t]) => t !== "thesis_file" && t !== "plagiarism_student_report" && detail.documents[t]).map(([t, label]) => (
                    <button key={t} onClick={() => download(detail.documents[t]!.id)} className="px-3 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] bg-white rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]">{label}</button>
                  ))}
                </div>
              </div>
            )}

            {detail.signature_table && <SignatureTable rows={detail.signature_table} />}
            {detail.stages && <StageTimeline stages={detail.stages} />}
            {detail.external_report && <ExternalReportTable thesisId={detail.id} rows={detail.external_report} onEnter={setEntering}
              onAppointment={(r, v) => api.patch(`/thesis/${detail.id}/evaluations/${r.id}/appointment-no`, { appointment_no: v }).then(() => { toast.success("Appointment number saved."); refreshDetail(); }).catch((e) => toast.error(apiErrorMessage(e, "Could not save the appointment number.")))} />}
            {entering && (
              <EvaluationFormModal thesisId={detail.id} evaluationId={entering.id} examinerName={entering.name} onBehalf onClose={() => setEntering(null)} onDone={refreshDetail} />
            )}
            {detail.can_send_viva && (
              <div className="bg-white rounded-2xl border border-gray-200 p-5 flex flex-wrap items-center justify-between gap-3">
                <p className="text-sm text-gray-700">Shows the examiners&apos; reports to the student, Major Advisor and HOD, and starts the Viva Voce.</p>
                <button onClick={() => { if (confirm("Send this student for Viva Voce? This cannot be undone.")) sendForViva.mutate(); }} disabled={sendForViva.isPending}
                  className="px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-50">
                  {sendForViva.isPending ? "Sending…" : "Send for Viva Voce"}
                </button>
              </div>
            )}
            {detail.viva_sent && <p className="text-sm font-semibold text-green-700">Sent for Viva Voce.</p>}
            {(detail.can_create_final || detail.has_final_gradesheet) && (
              <div className="bg-white rounded-2xl border border-gray-200 p-5 flex flex-wrap items-center justify-between gap-3">
                <p className="text-sm text-gray-700">
                  <span className="font-semibold">Final gradesheet</span>
                  {detail.has_final_gradesheet ? ` — ${detail.final_marks?.toFixed(2)} out of 100` : " — the average of the examiners' marks, sent to DPGS."}
                </p>
                {detail.has_final_gradesheet ? (
                  <button onClick={() => openThesisDocument(`/thesis/${detail.id}/final-gradesheet`)} className="px-3 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] bg-white rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]">View Final Gradesheet</button>
                ) : (
                  <button onClick={() => createFinal.mutate()} disabled={createFinal.isPending} className="px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-50">
                    {createFinal.isPending ? "Creating…" : "Create Final Gradesheet"}
                  </button>
                )}
              </div>
            )}

            {isMajorAdvisorStage && (
              <div className="bg-white rounded-2xl border border-gray-200 p-5 space-y-2">
                <p className="text-sm font-semibold text-gray-700">Certificate I (Form No. PG 27)</p>
                <p className="text-xs text-gray-500">
                  {certificateIReady ? "Generated and signed. You may proceed to approve this Initial Thesis." : "You must generate Certificate I for this submission before approving."}
                </p>
                <div className="flex items-center gap-2">
                  {detail.documents.certificate_i_pg27 && (
                    <button onClick={() => download(detail.documents.certificate_i_pg27!.id)} className="px-3 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] bg-white rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]">View Certificate I</button>
                  )}
                  {!certificateIReady && (
                    <button onClick={() => generateCertificateI.mutate()} disabled={generateCertificateI.isPending}
                      className="px-3 py-1.5 bg-gray-700 text-white rounded-lg text-xs font-semibold hover:bg-gray-800 disabled:opacity-50">
                      {generateCertificateI.isPending ? "Generating…" : "Generate Certificate I"}
                    </button>
                  )}
                </div>
              </div>
            )}

            {stage ? (
              <div className="border-t border-gray-100 pt-4">
                <p className="text-sm text-gray-700 mb-3">You are acting as <span className="font-semibold">{stage.role_label}</span>.</p>
                {!showRevert ? (
                  <div className="flex flex-wrap items-center gap-3">
                    <button onClick={() => setConfirmApprove(true)} disabled={approve.isPending}
                      className="flex items-center gap-1.5 px-4 py-2 bg-green-600 text-white rounded-xl text-sm font-semibold hover:bg-green-700 disabled:opacity-60">
                      <CheckCircle2 size={15} /> {approve.isPending ? "Approving…" : "Approve"}
                    </button>
                    {stage.stage_type !== "dpgs_final" && (
                      <button onClick={() => setShowRevert(true)}
                        className="flex items-center gap-1.5 px-4 py-2 border border-red-300 text-red-700 rounded-xl text-sm font-semibold hover:bg-red-50">
                        <RotateCcw size={15} /> Revert
                      </button>
                    )}
                  </div>
                ) : (
                  <div className="space-y-3" data-testid="thesis-revert-panel">
                    <h3 className="text-lg font-bold text-gray-900">Revert to Student</h3>
                    <p className="text-sm text-gray-600">The thesis returns to the student, who will see your remark and can correct and resubmit.</p>
                    <div>
                      <label className="block text-sm font-semibold text-gray-700 mb-1" htmlFor="thesis-revert-remark">Remark *</label>
                      <textarea id="thesis-revert-remark" value={remark} onChange={(e) => setRemark(e.target.value)} rows={4}
                        placeholder="Explain what the student needs to correct"
                        className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-red-400" />
                    </div>
                    <div className="flex gap-3">
                      <button onClick={() => { setShowRevert(false); setRemark(""); }} className="px-4 py-2 border border-gray-200 rounded-xl text-sm font-semibold text-gray-700 hover:bg-gray-50">Cancel</button>
                      <button onClick={() => revert.mutate()} disabled={!remark.trim() || revert.isPending}
                        className="px-4 py-2 bg-red-600 text-white rounded-xl text-sm font-semibold hover:bg-red-700 disabled:opacity-50">
                        {revert.isPending ? "Reverting…" : "Revert"}
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ) : (
              <p className="border-t border-gray-100 pt-4 text-sm text-gray-500">{oversight ? "Read-only view." : "You have no action pending on this thesis."}</p>
            )}
          </div>
        </div>
      )}
      {confirmApprove && stage && (
        <ConfirmDialog title={`Approve as ${stage.role_label}`} message="Approve this thesis and send it to the next stage?"
          confirmLabel="Yes, Approve" confirmClassName="bg-green-600 hover:bg-green-700 text-white"
          onConfirm={() => approve.mutate()} onCancel={() => setConfirmApprove(false)} />
      )}
    </div>
  );
}
