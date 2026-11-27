"use client";
// Revised Requests (BUSINESS_LOGIC.md AS) — post-approval revisions of a Synopsis, PPW or Advisory Committee.
// A revision starts with a reason + proceeding PDF, which is approved Major Advisor -> HOD -> Incharge Academic Cell
// (the starter's own step counts as done). Then the changes are made and go through the original approval chain.
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { CheckCircle2, Circle, Eye, FilePlus2, Loader2, RotateCcw, Upload, X } from "lucide-react";
import { api } from "@/services/api";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { PdfPreviewModal, apiErrorMessage, formatDateTime } from "@/components/ui/synopsis-parts";

export interface Revision {
  id: string; module: "synopsis" | "ppw" | "advisory_committee"; module_label: string; revision_number: number; title: string;
  target_id: string; new_target_id: string | null; student_name: string | null; student_roll: string | null;
  initiated_by: string | null; initiator_role: string; reason: string; status: string; status_label: string; waiting_for: string | null;
  steps: { label: string; skipped: boolean; approved_by: string | null; approved_at: string | null }[];
  reverted_by: string | null; reverted_at: string | null; revert_remark: string | null;
  proceedings: { id: string; version: number; filename: string; uploaded_at: string | null }[];
  can_act: boolean; can_reupload: boolean; can_cancel: boolean; created_at: string | null; completed_at: string | null;
  previous_version?: unknown;
}

// The shared api client defaults to JSON; multipart needs the header set explicitly (same as Progress Report uploads).
const MULTIPART = { headers: { "Content-Type": "multipart/form-data" } };

export const OPEN_STATUSES = ["ma_pending", "hod_pending", "incharge_pending", "reverted", "editing", "resubmitted"];
const STATUS_STYLE: Record<string, string> = {
  reverted: "bg-orange-100 text-orange-800", editing: "bg-sky-100 text-sky-800", resubmitted: "bg-indigo-100 text-indigo-800",
  approved: "bg-green-100 text-green-700", cancelled: "bg-gray-100 text-gray-600",
};

export function RevisionBadge({ n }: { n: number }) {
  return <span className="inline-flex items-center px-2 py-0.5 rounded-full text-xs font-bold bg-purple-100 text-purple-800">Revision {n}</span>;
}

function invalidate(qc: ReturnType<typeof useQueryClient>) {
  for (const k of ["ams-revisions", "ams-requests", "ams-synopsis-me", "ams-my-ppw", "ams-my-committee", "ams-committees", "ams-committee-detail"]) qc.invalidateQueries({ queryKey: [k] });
}

function PdfField({ file, onChange }: { file: File | null; onChange: (f: File | null) => void }) {
  return (
    <label className="block space-y-1">
      <span className="text-sm font-semibold text-gray-800">Proceeding (PDF)</span>
      <input type="file" accept="application/pdf,.pdf" onChange={(e) => onChange(e.target.files?.[0] ?? null)}
        className="block w-full text-sm file:mr-3 file:px-3 file:py-1.5 file:rounded-lg file:border-0 file:bg-[#E6F4F4] file:text-[#0D6E6E] file:font-semibold" />
      {file && <span className="text-xs text-gray-600">{file.name}</span>}
    </label>
  );
}

/** Full card of one revision: steps, proceedings, revert remark, and the actions the current user may take. */
export function RevisionCard({ rev }: { rev: Revision }) {
  const qc = useQueryClient();
  const [preview, setPreview] = useState<Revision["proceedings"][number] | null>(null);
  const [confirm, setConfirm] = useState<"approve" | "cancel" | null>(null);
  const [reverting, setReverting] = useState(false);
  const [remark, setRemark] = useState("");
  const [file, setFile] = useState<File | null>(null);

  const done = (msg: string) => { toast.success(msg); setConfirm(null); setReverting(false); setRemark(""); setFile(null); invalidate(qc); };
  const fail = (fallback: string) => (e: unknown) => { setConfirm(null); toast.error(apiErrorMessage(e, fallback)); };
  const approve = useMutation({ mutationFn: () => api.post(`/revisions/${rev.id}/approve`), onSuccess: () => done("Proceeding approved."), onError: fail("Could not approve.") });
  const revert = useMutation({ mutationFn: () => api.post(`/revisions/${rev.id}/revert`, { remark }), onSuccess: () => done("Returned with remark."), onError: fail("Could not revert.") });
  const cancel = useMutation({ mutationFn: () => api.post(`/revisions/${rev.id}/cancel`), onSuccess: () => done("Revision request cancelled."), onError: fail("Could not cancel.") });
  const reupload = useMutation({
    mutationFn: () => { const fd = new FormData(); fd.append("file", file as File); return api.post(`/revisions/${rev.id}/reupload`, fd, MULTIPART); },
    onSuccess: () => done("Corrected proceeding submitted."), onError: fail("Could not upload the proceeding."),
  });

  return (
    <div className="bg-white rounded-2xl border border-purple-200 p-4 space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <RevisionBadge n={rev.revision_number} />
        <span className="font-bold text-gray-900">{rev.module_label}</span>
        {rev.student_name && <span className="text-sm text-gray-600">— {rev.student_name}{rev.student_roll ? ` (${rev.student_roll})` : ""}</span>}
        <span className={`ml-auto px-2 py-0.5 rounded-full text-xs font-semibold ${STATUS_STYLE[rev.status] ?? "bg-amber-100 text-amber-800"}`}>{rev.status_label}</span>
      </div>
      <p className="text-sm text-gray-800"><span className="font-semibold">Reason:</span> {rev.reason}</p>
      <p className="text-xs text-gray-600">Requested by {rev.initiated_by ?? "—"} on {formatDateTime(rev.created_at)}</p>

      <ol className="flex flex-wrap gap-2">
        {rev.steps.map((s) => (
          <li key={s.label} className={`flex items-center gap-1.5 text-xs px-2 py-1 rounded-lg border ${s.approved_at ? "border-green-300 bg-green-50 text-green-800" : s.skipped ? "border-gray-200 bg-gray-50 text-gray-500" : "border-gray-300 text-gray-700"}`}>
            {s.approved_at ? <CheckCircle2 size={13} /> : <Circle size={13} />}
            {s.label}{s.skipped ? " (requester)" : s.approved_by ? ` — ${s.approved_by}` : ""}
          </li>
        ))}
      </ol>

      {rev.status === "reverted" && rev.revert_remark && (
        <div className="rounded-xl border border-orange-300 bg-orange-50 p-3 text-sm text-orange-900">
          <p className="font-semibold">Returned for correction by {rev.reverted_by} ({formatDateTime(rev.reverted_at)})</p>
          <p>{rev.revert_remark}</p>
        </div>
      )}
      {rev.status === "editing" && (
        <p className="text-sm text-sky-800 bg-sky-50 border border-sky-200 rounded-xl p-3">
          Proceeding approved. {rev.module === "advisory_committee" ? "The Major Advisor / HOD can now change the committee" : "The student can now edit and resubmit"} — the changes then go through the original approval chain.
        </p>
      )}

      <div className="flex flex-wrap gap-2">
        {rev.proceedings.map((p) => (
          <button key={p.id} onClick={() => setPreview(p)}
            className="flex items-center gap-1.5 px-3 py-1.5 border border-gray-300 rounded-lg text-xs font-semibold hover:bg-gray-50">
            <Eye size={13} /> Proceeding v{p.version}
          </button>
        ))}
      </div>

      {(rev.can_act || rev.can_reupload || rev.can_cancel) && (
        <div className="flex flex-wrap items-end gap-2 pt-1">
          {rev.can_act && !reverting && (
            <>
              <button onClick={() => setConfirm("approve")} className="flex items-center gap-1.5 px-4 py-2 bg-green-600 text-white rounded-lg text-sm font-semibold hover:bg-green-700">
                <CheckCircle2 size={15} /> Approve
              </button>
              <button onClick={() => setReverting(true)} className="flex items-center gap-1.5 px-4 py-2 border border-orange-500 text-orange-700 rounded-lg text-sm font-semibold hover:bg-orange-50">
                <RotateCcw size={15} /> Revert
              </button>
            </>
          )}
          {reverting && (
            <div className="w-full space-y-2">
              <textarea value={remark} onChange={(e) => setRemark(e.target.value)} rows={3} placeholder="Remark (required)"
                className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-orange-400" />
              <div className="flex gap-2">
                <button onClick={() => revert.mutate()} disabled={!remark.trim() || revert.isPending}
                  className="px-4 py-2 bg-orange-600 text-white rounded-lg text-sm font-semibold hover:bg-orange-700 disabled:opacity-50">
                  {revert.isPending ? "Reverting…" : "Revert with remark"}
                </button>
                <button onClick={() => setReverting(false)} className="px-4 py-2 border border-gray-300 rounded-lg text-sm">Cancel</button>
              </div>
            </div>
          )}
          {rev.can_reupload && (
            <div className="w-full flex flex-wrap items-end gap-2">
              <PdfField file={file} onChange={setFile} />
              <button onClick={() => reupload.mutate()} disabled={!file || reupload.isPending}
                className="flex items-center gap-1.5 px-4 py-2 bg-[#0D6E6E] text-white rounded-lg text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-50">
                {reupload.isPending ? <Loader2 size={15} className="animate-spin" /> : <Upload size={15} />} Upload corrected proceeding
              </button>
            </div>
          )}
          {rev.can_cancel && (
            <button onClick={() => setConfirm("cancel")} className="flex items-center gap-1.5 px-3 py-2 text-sm text-red-700 hover:underline">
              <X size={14} /> Cancel request
            </button>
          )}
        </div>
      )}

      {confirm === "approve" && (
        <ConfirmDialog title="Approve proceeding" message={`Approve the proceeding for ${rev.title}?`} confirmLabel="Yes, Approve"
          confirmClassName="bg-green-600 hover:bg-green-700 text-white" onConfirm={() => approve.mutate()} onCancel={() => setConfirm(null)} />
      )}
      {confirm === "cancel" && (
        <ConfirmDialog title="Cancel revision request" message="Withdraw this revision request? The approved version stays as it is." confirmLabel="Yes, Cancel request"
          confirmClassName="bg-red-600 hover:bg-red-700 text-white" onConfirm={() => cancel.mutate()} onCancel={() => setConfirm(null)} />
      )}
      {preview && <PdfPreviewModal title={`Proceeding v${preview.version}`} path={`/revisions/${rev.id}/proceedings/${preview.id}`}
        filename={preview.filename} onClose={() => setPreview(null)} />}
    </div>
  );
}

/** On a Synopsis / PPW / Committee page: the open revision of this target, or a form to request one. */
export function RevisionPanel({ module, targetId, canStart, what }: {
  module: Revision["module"]; targetId: string; canStart: boolean; what: string;
}) {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [reason, setReason] = useState("");
  const [file, setFile] = useState<File | null>(null);
  const { data = [] } = useQuery<Revision[]>({
    queryKey: ["ams-revisions", "all", module],
    queryFn: async () => (await api.get("/revisions", { params: { scope: "all", module } })).data,
  });
  const mine = data.filter((r) => r.target_id === targetId || r.new_target_id === targetId);
  const current = mine.find((r) => OPEN_STATUSES.includes(r.status));
  const completed = mine.filter((r) => r.status === "approved").length;

  const start = useMutation({
    mutationFn: () => {
      const fd = new FormData();
      fd.append("module", module); fd.append("target_id", targetId); fd.append("reason", reason); fd.append("file", file as File);
      return api.post("/revisions", fd, MULTIPART);
    },
    onSuccess: () => { toast.success("Revision requested. Your Major Advisor / HOD / Incharge will review the proceeding."); setOpen(false); setReason(""); setFile(null); invalidate(qc); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not request the revision.")),
  });

  if (current) return <RevisionCard rev={current} />;
  if (!canStart && !completed) return null;
  return (
    <section className="bg-white rounded-2xl border border-purple-200 p-4 space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="font-bold text-gray-900">Revision of the approved {what}</h2>
        {completed > 0 && <span className="text-xs text-gray-600">{completed} revision{completed > 1 ? "s" : ""} approved so far</span>}
        {canStart && !open && (
          <button onClick={() => setOpen(true)} className="ml-auto flex items-center gap-1.5 px-4 py-2 bg-purple-700 text-white rounded-lg text-sm font-semibold hover:bg-purple-800">
            <FilePlus2 size={15} /> Request revision
          </button>
        )}
      </div>
      {open && (
        <div className="space-y-3">
          <p className="text-sm text-gray-600">Upload the proceeding (PDF) and give the reason. It is approved by the Major Advisor, HOD and Incharge Academic Cell; then the {what} opens for changes and goes through its original approval chain again.</p>
          <textarea value={reason} onChange={(e) => setReason(e.target.value)} rows={3} placeholder="Reason for the revision"
            className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-purple-500" />
          <PdfField file={file} onChange={setFile} />
          <div className="flex gap-2">
            <button onClick={() => start.mutate()} disabled={!reason.trim() || !file || start.isPending}
              className="flex items-center gap-1.5 px-4 py-2 bg-purple-700 text-white rounded-lg text-sm font-semibold hover:bg-purple-800 disabled:opacity-50">
              {start.isPending ? <Loader2 size={15} className="animate-spin" /> : <Upload size={15} />} Submit revision request
            </button>
            <button onClick={() => setOpen(false)} className="px-4 py-2 border border-gray-300 rounded-lg text-sm">Cancel</button>
          </div>
        </div>
      )}
    </section>
  );
}
