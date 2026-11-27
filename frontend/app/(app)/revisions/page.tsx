"use client";
// Revised Requests (BUSINESS_LOGIC.md AS) — post-approval revisions of Synopsis / PPW / Advisory Committee.
// Approvers act on the proceeding here; the changes themselves are made on the Synopsis / PPW / committee page.
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { FilePen, Loader2 } from "lucide-react";
import { api } from "@/services/api";
import { OPEN_STATUSES, RevisionCard, type Revision } from "@/components/ui/revision-parts";

const TABS = [
  { key: "action", label: "Awaiting you" }, { key: "open", label: "In progress" }, { key: "approved", label: "Approved" }, { key: "all", label: "All" },
] as const;
const MODULES = [{ key: "", label: "All modules" }, { key: "synopsis", label: "Synopsis" }, { key: "ppw", label: "PPW" }, { key: "advisory_committee", label: "Advisory Committee" }];

export default function RevisionsPage() {
  const [tab, setTab] = useState<(typeof TABS)[number]["key"]>("action");
  const [module, setModule] = useState("");
  const { data = [], isLoading } = useQuery<Revision[]>({
    queryKey: ["ams-revisions", "all"],
    queryFn: async () => (await api.get("/revisions", { params: { scope: "all" } })).data,
  });
  const pick = {
    action: (r: Revision) => r.can_act || r.can_reupload,
    open: (r: Revision) => OPEN_STATUSES.includes(r.status),
    approved: (r: Revision) => r.status === "approved",
    all: () => true,
  };
  const rows = data.filter((r) => (!module || r.module === module) && pick[tab](r));

  return (
    <div className="p-6 max-w-5xl space-y-5">
      <div>
        <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><FilePen size={24} className="text-purple-700" />Revised Requests</h1>
        <p className="text-gray-700 text-base mt-1">Revisions of an already approved Synopsis, PPW or Advisory Committee. Each needs a proceeding approved by the Major Advisor, HOD and Incharge Academic Cell, then goes through its original approval chain again.</p>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        {TABS.map((t) => (
          <button key={t.key} onClick={() => setTab(t.key)}
            className={`px-4 py-2 rounded-xl text-sm font-semibold ${tab === t.key ? "bg-purple-700 text-white" : "bg-white border border-gray-300 text-gray-700 hover:bg-gray-50"}`}>
            {t.label} <span className="opacity-75">({data.filter((r) => (!module || r.module === module) && pick[t.key](r)).length})</span>
          </button>
        ))}
        <select value={module} onChange={(e) => setModule(e.target.value)} className="ml-auto border border-gray-300 rounded-xl px-3 py-2 text-sm">
          {MODULES.map((m) => <option key={m.key} value={m.key}>{m.label}</option>)}
        </select>
      </div>
      {isLoading ? <div className="flex justify-center py-16"><Loader2 className="animate-spin text-gray-600" /></div>
        : rows.length === 0 ? <p className="bg-white rounded-2xl border border-gray-200 p-8 text-center text-gray-600">No revised requests here.</p>
        : <div className="space-y-3">{rows.map((r) => <RevisionCard key={r.id} rev={r} />)}</div>}
    </div>
  );
}
