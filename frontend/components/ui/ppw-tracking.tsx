"use client";
// Approved PPW tracking (BUSINESS_LOGIC.md AT.2): a button in the PPW section that opens every PPW the user may view.
// DPGS-approved ones have a Details view (approvers, revisions, PDF); in-progress ones show their status only.
import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { CheckCircle2, Download, Eye, FileCheck2, Loader2, Search, X } from "lucide-react";
import { api } from "@/services/api";
import { blobErrorMessage, downloadPdf, formatDateTime } from "@/components/ui/synopsis-parts";
import { RevisionBadge } from "@/components/ui/revision-parts";

interface TrackedPpw {
  ppw_id: string; student_name: string | null; student_roll: string | null; department_name: string | null; department_id: string | null;
  program_name: string | null; program_id: string | null; research_title: string | null; status: string; status_label: string;
  approved: boolean; submitted_at: string | null; approved_at?: string | null;
  approvers?: { level: string; name: string | null; at: string | null }[];
  revisions_approved?: number; open_revision?: { revision_number: number; status_label: string } | null;
}

function Details({ row, onClose }: { row: TrackedPpw; onClose: () => void }) {
  const download = useMutation({
    mutationFn: () => downloadPdf(`/ppw/${row.ppw_id}/document`, `PPW-${(row.student_roll ?? row.ppw_id).replace(/[^a-zA-Z0-9_-]/g, "-")}.pdf`),
    onError: async (e) => toast.error(await blobErrorMessage(e, "Could not download the PPW document.")),
  });
  return (
    <div className="fixed inset-0 bg-black/40 z-[70] flex items-center justify-center p-4" onClick={onClose}>
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-2xl p-6 space-y-4 max-h-[90vh] overflow-auto" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 className="text-xl font-bold text-gray-900">{row.student_name ?? "—"} <span className="text-gray-500 font-mono text-base">{row.student_roll}</span></h3>
            <p className="text-sm text-gray-600">{row.department_name ?? "—"} · {row.program_name ?? "—"}</p>
          </div>
          <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
        </div>
        <p className="text-sm"><span className="font-semibold">Research title:</span> {row.research_title ?? "—"}</p>
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <span className="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-green-100 text-green-700 font-semibold"><CheckCircle2 size={14} /> Approved {formatDateTime(row.approved_at)}</span>
          {!!row.revisions_approved && <RevisionBadge n={row.revisions_approved} />}
          {row.open_revision && <span className="text-purple-800">Revision {row.open_revision.revision_number} open — {row.open_revision.status_label}</span>}
        </div>
        <table className="w-full text-sm border border-gray-200 rounded-xl overflow-hidden">
          <thead className="bg-gray-50"><tr>{["Level", "Approved by", "Date"].map((h) => <th key={h} className="text-left px-3 py-2 font-semibold text-gray-600">{h}</th>)}</tr></thead>
          <tbody>
            {(row.approvers ?? []).map((a, i) => (
              <tr key={i} className="border-t border-gray-100"><td className="px-3 py-2">{a.level}</td><td className="px-3 py-2">{a.name ?? "—"}</td><td className="px-3 py-2">{formatDateTime(a.at)}</td></tr>
            ))}
          </tbody>
        </table>
        <button onClick={() => download.mutate()} disabled={download.isPending}
          className="flex items-center gap-1.5 px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-60">
          {download.isPending ? <Loader2 size={15} className="animate-spin" /> : <Download size={15} />} Download PPW (PDF)
        </button>
      </div>
    </div>
  );
}

function TrackingModal({ onClose }: { onClose: () => void }) {
  const [q, setQ] = useState("");
  const [dept, setDept] = useState("");
  const [prog, setProg] = useState("");
  const [onlyApproved, setOnlyApproved] = useState(true);
  const [details, setDetails] = useState<TrackedPpw | null>(null);
  const { data = [], isLoading } = useQuery<TrackedPpw[]>({
    queryKey: ["ams-ppw-tracking"],
    queryFn: async () => (await api.get("/ppw/tracking")).data,
  });
  const options = (key: "department" | "program") =>
    [...new Map(data.filter((r) => r[`${key}_id`]).map((r) => [r[`${key}_id`] as string, r[`${key}_name`] ?? "—"])).entries()];
  const needle = q.trim().toLowerCase();
  const rows = data.filter((r) => (!onlyApproved || r.approved) && (!dept || r.department_id === dept) && (!prog || r.program_id === prog)
    && (!needle || [r.student_name, r.student_roll, r.research_title].some((v) => (v ?? "").toLowerCase().includes(needle))));

  return (
    <>
      <div className="fixed inset-0 bg-black/40 z-[60] flex items-center justify-center p-4" onClick={onClose}>
        <div className="bg-white rounded-2xl shadow-2xl w-full max-w-5xl p-6 space-y-4 max-h-[90vh] flex flex-col" onClick={(e) => e.stopPropagation()}>
          <div className="flex items-center justify-between">
            <h3 className="text-xl font-bold text-gray-900 flex items-center gap-2"><FileCheck2 size={20} className="text-[#0D6E6E]" />Approved PPWs</h3>
            <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
          </div>
          <div className="flex flex-wrap gap-2 items-center">
            <label className="relative">
              <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
              <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search student, roll no., title"
                className="pl-9 pr-3 py-2 border border-gray-300 rounded-xl text-sm w-64" />
            </label>
            <select value={dept} onChange={(e) => setDept(e.target.value)} className="border border-gray-300 rounded-xl px-3 py-2 text-sm">
              <option value="">All departments</option>
              {options("department").map(([id, name]) => <option key={id} value={id}>{name}</option>)}
            </select>
            <select value={prog} onChange={(e) => setProg(e.target.value)} className="border border-gray-300 rounded-xl px-3 py-2 text-sm">
              <option value="">All programmes</option>
              {options("program").map(([id, name]) => <option key={id} value={id}>{name}</option>)}
            </select>
            <div className="ml-auto flex rounded-xl border border-gray-300 overflow-hidden text-sm font-semibold">
              <button onClick={() => setOnlyApproved(true)} className={`px-3 py-2 ${onlyApproved ? "bg-[#0D6E6E] text-white" : "bg-white text-gray-700"}`}>Approved ({data.filter((r) => r.approved).length})</button>
              <button onClick={() => setOnlyApproved(false)} className={`px-3 py-2 ${!onlyApproved ? "bg-[#0D6E6E] text-white" : "bg-white text-gray-700"}`}>All ({data.length})</button>
            </div>
          </div>
          <div className="overflow-auto border border-gray-200 rounded-xl">
            {isLoading ? <div className="flex justify-center py-12"><Loader2 className="animate-spin text-gray-600" /></div>
              : rows.length === 0 ? <p className="p-8 text-center text-gray-500">No PPWs to show.</p> : (
              <table className="w-full text-sm">
                <thead className="bg-gray-50 sticky top-0"><tr>{["Student", "Department / Programme", "Research Title", "Status", "Approved on", ""].map((h) => (
                  <th key={h} className="text-left px-3 py-2 font-semibold text-gray-600">{h}</th>))}</tr></thead>
                <tbody>
                  {rows.map((r) => (
                    <tr key={r.ppw_id} className="border-t border-gray-100">
                      <td className="px-3 py-2"><p className="font-semibold">{r.student_name ?? "—"}</p><p className="text-xs text-gray-500 font-mono">{r.student_roll}</p></td>
                      <td className="px-3 py-2">{r.department_name ?? "—"}<p className="text-xs text-gray-500">{r.program_name ?? "—"}</p></td>
                      <td className="px-3 py-2 max-w-xs">{r.research_title ?? "—"}</td>
                      <td className="px-3 py-2">
                        <span className={`px-2 py-0.5 rounded-full text-xs font-semibold ${r.approved ? "bg-green-100 text-green-700" : "bg-amber-100 text-amber-800"}`}>{r.status_label}</span>
                        {r.open_revision && <p className="text-xs text-purple-800 mt-1">Revision {r.open_revision.revision_number} open</p>}
                      </td>
                      <td className="px-3 py-2 whitespace-nowrap">{r.approved ? formatDateTime(r.approved_at) : "—"}</td>
                      <td className="px-3 py-2">
                        {r.approved && (
                          <button onClick={() => setDetails(r)} className="flex items-center gap-1 px-3 py-1.5 border border-[#0D6E6E] text-[#0D6E6E] rounded-lg text-xs font-semibold hover:bg-[#E6F4F4]">
                            <Eye size={13} /> Details
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      </div>
      {details && <Details row={details} onClose={() => setDetails(null)} />}
    </>
  );
}

export function PpwTrackingButton() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button onClick={() => setOpen(true)}
        className="inline-flex items-center gap-1.5 px-4 py-2 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl text-sm font-semibold hover:bg-[#E6F4F4]">
        <FileCheck2 size={15} /> Approved PPWs
      </button>
      {open && <TrackingModal onClose={() => setOpen(false)} />}
    </>
  );
}
