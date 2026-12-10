"use client";
import { useParams, useRouter } from "next/navigation";
import { ArrowLeft, UserCheck } from "lucide-react";
import { PanelProposalForm } from "@/components/ui/comprehensive-panel-form";

export default function ProposePanelPage() {
  const { applicationId } = useParams<{ applicationId: string }>();
  const router = useRouter();
  return (
    <div className="p-6 max-w-5xl space-y-5">
      <button onClick={() => router.back()} className="flex items-center gap-1.5 text-sm font-semibold text-[#0D6E6E] hover:underline"><ArrowLeft size={16} /> Back</button>
      <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><UserCheck size={24} className="text-[#0D6E6E]" />Propose 5 External Examiners</h1>
      <PanelProposalForm applicationId={applicationId} onDone={() => router.back()} />
    </div>
  );
}
