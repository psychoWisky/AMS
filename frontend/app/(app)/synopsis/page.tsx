"use client";
import { useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/services/api";
import { toast } from "sonner";
import { ScrollText, Loader2, Eye, Download, Send, Lock, Plus, Save } from "lucide-react";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import {
  ApprovalTable, PdfPreviewModal, RevertNotice, StudentInfoCard, SynopsisHistory, SynopsisStatusBadge, SYNOPSIS_SECTIONS,
  apiErrorMessage, blobErrorMessage, downloadPdf, formatDateTime, type SynopsisDetail, type SynopsisSectionKey,
} from "@/components/ui/synopsis-parts";
import { RevisionPanel } from "@/components/ui/revision-parts";

// Student's First Synopsis. Every value about the student (name, roll, programme, disciplines, college) comes from
// the backend and is read-only here. The student types items 1-7 of the form; the backend generates the document,
// enforces ownership, completeness at submit, one First Synopsis per student, and the workflow.

type FormState = { title: string; declaration_accepted: boolean } & Record<SynopsisSectionKey, string>;

function formFrom(d: SynopsisDetail): FormState {
  const f = { title: d.title ?? "", declaration_accepted: d.declaration_accepted } as FormState;
  for (const { key } of SYNOPSIS_SECTIONS) f[key] = d[key] ?? "";
  return f;
}

export default function SynopsisPage() {
  const qc = useQueryClient();
  const [draft, setDraft] = useState<FormState | null>(null);   // null = no unsaved edit
  const [confirmSubmit, setConfirmSubmit] = useState(false);
  const [preview, setPreview] = useState(false);

  const { data, isLoading, isError } = useQuery<SynopsisDetail | null>({
    queryKey: ["ams-synopsis-me"],
    queryFn: async () => {
      try {
        return (await api.get<SynopsisDetail>("/synopsis/me")).data;
      } catch (e) {
        if ((e as { response?: { status?: number } })?.response?.status === 404) return null;
        throw e;
      }
    },
    retry: false,
  });

  const saved = data ? formFrom(data) : null;
  const form = draft ?? saved;
  const setField = <K extends keyof FormState>(key: K, value: FormState[K]) => form && setDraft({ ...form, [key]: value });

  const refresh = () => qc.invalidateQueries({ queryKey: ["ams-synopsis-me"] });

  const create = useMutation({
    mutationFn: () => api.post("/synopsis", {}),
    onSuccess: () => { toast.success("Synopsis created."); refresh(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not create the Synopsis.")),
  });
  const save = useMutation({
    mutationFn: () => api.patch(`/synopsis/${data?.id}`, form),
    onSuccess: () => { toast.success("Synopsis saved."); setDraft(null); refresh(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not save the Synopsis.")),
  });
  const submit = useMutation({
    mutationFn: () => api.patch(`/synopsis/${data?.id}/submit`),
    onSuccess: () => { toast.success("Synopsis submitted for approval."); setConfirmSubmit(false); refresh(); },
    onError: (e) => { setConfirmSubmit(false); toast.error(apiErrorMessage(e, "Could not submit the Synopsis.")); },
  });
  const download = useMutation({
    mutationFn: () => downloadPdf(`/synopsis/${data?.id}/document`, "synopsis.pdf"),
    onError: async (e) => toast.error(await blobErrorMessage(e, "Download failed.")),
  });

  if (isLoading) return <div className="flex justify-center py-24"><Loader2 className="animate-spin text-gray-600" /></div>;
  if (isError) return <div className="p-6"><p className="text-red-700">Could not load your Synopsis. Please try again.</p></div>;

  const header = (
    <div>
      <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><ScrollText size={24} className="text-[#0D6E6E]" />Synopsis</h1>
      <p className="text-gray-700 text-base mt-1">Synopsis of Thesis/Dissertation Problem — {data?.synopsis_type === "revise" ? "Revised Synopsis" : "First Synopsis"}</p>
    </div>
  );

  if (!data || !form || !saved) {
    return (
      <div className="p-6 max-w-3xl space-y-6">
        {header}
        <div className="bg-white rounded-2xl border border-gray-200 p-8 text-center">
          <p className="text-gray-800 mb-1 font-semibold">You have not created your First Synopsis yet.</p>
          <p className="text-gray-600 text-sm mb-5">A student can have only one First Synopsis. Your name, roll number, programme, disciplines and college are filled in automatically from your AMS record.</p>
          <button onClick={() => create.mutate()} disabled={create.isPending}
            className="inline-flex items-center gap-2 px-5 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-semibold hover:bg-[#178F8F] disabled:opacity-60">
            {create.isPending ? <Loader2 size={16} className="animate-spin" /> : <Plus size={16} />} Create First Synopsis
          </button>
        </div>
      </div>
    );
  }

  const dirty = JSON.stringify(form) !== JSON.stringify(saved);
  const missing = [!saved.title.trim() && "1. Title of the Research Problem", ...SYNOPSIS_SECTIONS.filter((s) => !saved[s.key].trim()).map((s) => s.label)].filter(Boolean);
  const canSubmit = data.can_edit && !dirty && missing.length === 0 && saved.declaration_accepted;
  const submitHint = dirty ? "Save your changes before submitting."
    : missing.length ? `Fill in: ${missing.join("; ")}.`
    : !saved.declaration_accepted ? "Accept the declaration." : null;
  const resubmitting = data.status === "reverted";

  return (
    <div className="p-6 max-w-5xl space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        {header}
        <SynopsisStatusBadge status={data.status} label={data.status_label} />
      </div>

      {data.revert_info && <RevertNotice info={data.revert_info} />}

      {data.status === "approved" && (
        <div className="rounded-2xl border border-green-300 bg-green-50 p-4 flex items-start gap-3">
          <Lock size={18} className="text-green-700 mt-0.5" />
          <div className="text-sm text-green-900">
            <p className="font-bold">Approved on {formatDateTime(data.approved_at)}</p>
            <p>Your Synopsis has received final approval and can no longer be edited. The approved document is frozen.</p>
          </div>
        </div>
      )}

      <RevisionPanel module="synopsis" targetId={data.id} canStart={data.status === "approved"} what="Synopsis" />

      <section className="space-y-2">
        <h2 className="text-lg font-bold text-gray-900">Your details</h2>
        <p className="text-sm text-gray-600">Filled in automatically from your AMS record — they cannot be edited here.</p>
        <StudentInfoCard student={data.student} title={data.title} />
      </section>

      <section className="bg-white rounded-2xl border border-gray-200 p-5 space-y-5">
        <h2 className="text-lg font-bold text-gray-900">Synopsis</h2>
        <label className="block space-y-1.5">
          <span className="font-semibold text-gray-800">1. Title of the Research Problem</span>
          <textarea value={form.title} onChange={(e) => setField("title", e.target.value)} rows={2} disabled={!data.can_edit}
            placeholder="Enter the title of your research problem"
            className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:bg-gray-50" />
        </label>
        {SYNOPSIS_SECTIONS.map(({ key, label }) => (
          <label key={key} className="block space-y-1.5">
            <span className="font-semibold text-gray-800">{label}</span>
            <textarea value={form[key]} onChange={(e) => setField(key, e.target.value)} rows={key === "collaboration" || key === "tentative_budget" ? 3 : 6}
              disabled={!data.can_edit}
              className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:bg-gray-50 whitespace-pre-wrap" />
          </label>
        ))}
      </section>

      <section className="space-y-2">
        <h2 className="text-lg font-bold text-gray-900">Advisory Committee</h2>
        <ApprovalTable committee={data.committee} approvals={data.approvals} />
      </section>

      <section className="bg-white rounded-2xl border border-gray-200 p-5 space-y-4">
        <label className="flex items-start gap-3">
          <input type="checkbox" checked={form.declaration_accepted} disabled={!data.can_edit}
            onChange={(e) => setField("declaration_accepted", e.target.checked)} className="mt-1 h-4 w-4 accent-[#0D6E6E]" />
          <span className="text-gray-800"><span className="font-semibold">Declaration:</span> The work could be completed with the existing facilities of the university/collaborating institutes.</span>
        </label>
        <div className="flex flex-wrap gap-2">
          {data.can_edit && (
            <button onClick={() => save.mutate()} disabled={!dirty || save.isPending}
              className="flex items-center gap-1.5 px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-50">
              {save.isPending ? <Loader2 size={15} className="animate-spin" /> : <Save size={15} />} Save
            </button>
          )}
          <button onClick={() => setPreview(true)} disabled={dirty} title={dirty ? "Save first to preview your latest changes" : undefined}
            className="flex items-center gap-1.5 px-4 py-2 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl text-sm font-semibold hover:bg-[#E6F4F4] disabled:opacity-50">
            <Eye size={15} /> {data.status === "approved" ? "View approved document" : "Preview generated synopsis"}
          </button>
          <button onClick={() => download.mutate()} disabled={download.isPending || dirty}
            className="flex items-center gap-1.5 px-4 py-2 border border-gray-300 rounded-xl text-sm font-semibold hover:bg-gray-50 disabled:opacity-50">
            {download.isPending ? <Loader2 size={15} className="animate-spin" /> : <Download size={15} />} Download PDF
          </button>
        </div>
      </section>

      {data.can_edit && (
        <section className="bg-white rounded-2xl border border-gray-200 p-5">
          <button onClick={() => setConfirmSubmit(true)} disabled={!canSubmit || submit.isPending}
            className="flex items-center gap-2 px-5 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-semibold hover:bg-[#178F8F] disabled:opacity-50">
            <Send size={16} /> {resubmitting ? "Resubmit Synopsis" : "Submit Synopsis"}
          </button>
          {submitHint && <p className="text-sm text-amber-700 mt-2">{submitHint}</p>}
          <p className="text-xs text-gray-500 mt-2">Submitting sends the Synopsis to your Major Advisor, then every Advisory Committee member, the HOD, the Incharge Academic Cell and the DPGS.</p>
        </section>
      )}

      {data.history.length > 0 && (
        <section className="space-y-2">
          <h2 className="text-lg font-bold text-gray-900">Approval history</h2>
          <SynopsisHistory history={data.history} />
        </section>
      )}

      {confirmSubmit && (
        <ConfirmDialog title={resubmitting ? "Resubmit Synopsis" : "Submit Synopsis"}
          message="Your Synopsis will be sent for approval starting with your Major Advisor. You cannot edit it while it is under approval."
          confirmLabel="Yes, Submit" confirmClassName="bg-[#0D6E6E] hover:bg-[#178F8F] text-white"
          onConfirm={() => submit.mutate()} onCancel={() => setConfirmSubmit(false)} />
      )}
      {preview && <PdfPreviewModal title="Synopsis Document" path={`/synopsis/${data.id}/document`} params={{ inline: "true" }} filename="synopsis.pdf" onClose={() => setPreview(false)} />}
    </div>
  );
}
