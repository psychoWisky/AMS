"use client";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2, Plus } from "lucide-react";
import { api } from "@/services/api";
import { apiErrorMessage } from "@/components/ui/comprehensive-exam-parts";

const EMPTY = { name: "", specialization: "", designation: "", email: "", phone: "", institution: "" };
const FIELDS = ["name", "specialization", "designation", "email", "phone", "institution"] as const;

// The 5-examiner proposal form for a PhD student's Comprehensive Examination (one copy, used by the proposal page and the External Examiners tab).
export function PanelProposalForm({ applicationId, onDone }: { applicationId: string; onDone: () => void }) {
  const qc = useQueryClient();
  const [proposals, setProposals] = useState(Array.from({ length: 5 }, () => ({ ...EMPTY })));
  const submit = useMutation({
    mutationFn: () => api.post("/comprehensive-exam/external-panel", { application_id: applicationId, proposals }),
    onSuccess: () => {
      toast.success("External Examiner panel submitted for approval.");
      for (const k of ["ams-comp-exam-panel-mine", "ams-comp-exam-detail", "ams-comp-exam-applications"]) qc.invalidateQueries({ queryKey: [k] });
      onDone();
    },
    onError: (e) => toast.error(apiErrorMessage(e, "Could not submit the External Examiner panel.")),
  });
  const ready = proposals.every((p) => Object.values(p).every((v) => v.trim()));
  return (
    <div className="space-y-4">
      <p className="text-sm text-gray-600">Exactly <b>5</b> examiners are required. The Vice Chancellor will later select 1 of them.</p>
      {proposals.map((p, i) => (
        <div key={i} className="bg-white border border-gray-200 rounded-xl p-4">
          <p className="text-sm font-bold text-gray-800 mb-2">Examiner {i + 1}</p>
          <div className="grid grid-cols-1 md:grid-cols-3 gap-3">
            {FIELDS.map((f) => (
              <div key={f}>
                <label className="block text-xs font-semibold text-gray-600 mb-1 capitalize">{f}</label>
                <input value={p[f]} onChange={(e) => setProposals((prev) => prev.map((x, idx) => (idx === i ? { ...x, [f]: e.target.value } : x)))}
                  className="w-full border border-gray-300 rounded-lg px-2.5 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
              </div>
            ))}
          </div>
        </div>
      ))}
      <button onClick={() => submit.mutate()} disabled={!ready || submit.isPending}
        className="flex items-center gap-2 px-5 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-semibold hover:bg-[#178F8F] disabled:opacity-50 disabled:cursor-not-allowed">
        {submit.isPending ? <Loader2 size={16} className="animate-spin" /> : <Plus size={16} />} {submit.isPending ? "Submitting…" : "Submit for Approval"}
      </button>
    </div>
  );
}
