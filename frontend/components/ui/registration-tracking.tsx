"use client";
// Approved Course Registration tracking (BUSINESS_LOGIC.md AV.3) — same pattern as "Approved PPWs". Uses the existing,
// already role-scoped GET /enrollment/registrations (Major Advisor: their students; HOD: department; Incharge: scope;
// DPGS / Super Admin: all). DPGS-approved rows have Details (signatures, courses, card PDF); the rest show status only.
import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { CheckCircle2, Download, Eye, FileCheck2, Loader2, Search, X } from "lucide-react";
import { api } from "@/services/api";
import { blobErrorMessage, downloadPdf } from "@/components/ui/synopsis-parts";

interface Reg {
  id: string; student_name: string | null; student_roll: string | null; department_name: string | null; program_name: string | null;
  semester_name: string | null; academic_year: string | null; stage: string; status_label: string; selected_credits: number;
  items: { id: string; course_number: string | null; course_title: string | null; credits: number | null }[];
  signatures: { level: string; title: string; signed: boolean; name: string | null; signed_at: string | null }[];
}

function Details({ r, onClose }: { r: Reg; onClose: () => void }) {
  const download = useMutation({
    mutationFn: () => downloadPdf(`/enrollment/registrations/${r.id}/document`, `Registration-Card-${(r.student_roll ?? r.id).replace(/[^a-zA-Z0-9_-]/g, "-")}.pdf`),
    onError: async (e) => toast.error(await blobErrorMessage(e, "Could not download the Registration Card.")),
  });
  return (
    <div className="fixed inset-0 bg-black/40 z-[70] flex items-center justify-center p-4" onClick={onClose}>
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-2xl p-6 space-y-4 max-h-[90vh] overflow-auto" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 className="text-xl font-bold text-gray-900">{r.student_name ?? "—"} <span className="text-gray-500 font-mono text-base">{r.student_roll}</span></h3>
            <p className="text-sm text-gray-600">{r.department_name ?? "—"} · {r.program_name ?? "—"} · {r.semester_name ?? "—"} {r.academic_year ?? ""}</p>
          </div>
          <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
        </div>
        <table className="w-full text-sm border border-gray-200 rounded-xl overflow-hidden">
          <thead className="bg-gray-50"><tr>{["Level", "Signed by", "Date"].map((h) => <th key={h} className="text-left px-3 py-2 font-semibold text-gray-600">{h}</th>)}</tr></thead>
          <tbody>
            {r.signatures.map((s) => (
              <tr key={s.level} className="border-t border-gray-100">
                <td className="px-3 py-2">{s.level}</td>
                <td className="px-3 py-2">{s.signed ? <span className="inline-flex items-center gap-1 text-green-700"><CheckCircle2 size={14} />{s.name ?? "—"}</span> : "—"}</td>
                <td className="px-3 py-2">{s.signed_at ?? "—"}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <div>
          <p className="font-semibold text-gray-800 mb-1">Courses ({r.selected_credits} credits)</p>
          <ul className="text-sm text-gray-700 list-disc pl-5">
            {r.items.map((c) => <li key={c.id}>{c.course_number} — {c.course_title} ({c.credits ?? "—"})</li>)}
          </ul>
        </div>
        <button onClick={() => download.mutate()} disabled={download.isPending}
          className="flex items-center gap-1.5 px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-60">
          {download.isPending ? <Loader2 size={15} className="animate-spin" /> : <Download size={15} />} Download Registration Card (PDF)
        </button>
      </div>
    </div>
  );
}

function TrackingModal({ onClose }: { onClose: () => void }) {
  const [q, setQ] = useState("");
  const [onlyApproved, setOnlyApproved] = useState(true);
  const [details, setDetails] = useState<Reg | null>(null);
  const { data = [], isLoading } = useQuery<Reg[]>({
    queryKey: ["ams-registration-tracking"],
    queryFn: async () => (await api.get("/enrollment/registrations")).data,
  });
  const needle = q.trim().toLowerCase();
  const rows = data.filter((r) => (!onlyApproved || r.stage === "dpgs_approved")
    && (!needle || [r.student_name, r.student_roll, r.semester_name, r.academic_year].some((v) => (v ?? "").toLowerCase().includes(needle))));
  return (
    <>
      <div className="fixed inset-0 bg-black/40 z-[60] flex items-center justify-center p-4" onClick={onClose}>
        <div className="bg-white rounded-2xl shadow-2xl w-full max-w-5xl p-6 space-y-4 max-h-[90vh] flex flex-col" onClick={(e) => e.stopPropagation()}>
          <div className="flex items-center justify-between">
            <h3 className="text-xl font-bold text-gray-900 flex items-center gap-2"><FileCheck2 size={20} className="text-[#0D6E6E]" />Approved Registrations</h3>
            <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
          </div>
          <div className="flex flex-wrap gap-2 items-center">
            <label className="relative">
              <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
              <input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search student, roll no., semester"
                className="pl-9 pr-3 py-2 border border-gray-300 rounded-xl text-sm w-64" />
            </label>
            <div className="ml-auto flex rounded-xl border border-gray-300 overflow-hidden text-sm font-semibold">
              <button onClick={() => setOnlyApproved(true)} className={`px-3 py-2 ${onlyApproved ? "bg-[#0D6E6E] text-white" : "bg-white text-gray-700"}`}>Approved ({data.filter((r) => r.stage === "dpgs_approved").length})</button>
              <button onClick={() => setOnlyApproved(false)} className={`px-3 py-2 ${!onlyApproved ? "bg-[#0D6E6E] text-white" : "bg-white text-gray-700"}`}>All ({data.length})</button>
            </div>
          </div>
          <div className="overflow-auto border border-gray-200 rounded-xl">
            {isLoading ? <div className="flex justify-center py-12"><Loader2 className="animate-spin text-gray-600" /></div>
              : rows.length === 0 ? <p className="p-8 text-center text-gray-500">No course registrations to show.</p> : (
              <table className="w-full text-sm">
                <thead className="bg-gray-50 sticky top-0"><tr>{["Student", "Department / Programme", "Semester", "Credits", "Status", ""].map((h) => (
                  <th key={h} className="text-left px-3 py-2 font-semibold text-gray-600">{h}</th>))}</tr></thead>
                <tbody>
                  {rows.map((r) => (
                    <tr key={r.id} className="border-t border-gray-100">
                      <td className="px-3 py-2"><p className="font-semibold">{r.student_name ?? "—"}</p><p className="text-xs text-gray-500 font-mono">{r.student_roll}</p></td>
                      <td className="px-3 py-2">{r.department_name ?? "—"}<p className="text-xs text-gray-500">{r.program_name ?? "—"}</p></td>
                      <td className="px-3 py-2">{r.semester_name ?? "—"}<p className="text-xs text-gray-500">{r.academic_year ?? ""}</p></td>
                      <td className="px-3 py-2">{r.selected_credits}</td>
                      <td className="px-3 py-2">
                        <span className={`px-2 py-0.5 rounded-full text-xs font-semibold ${r.stage === "dpgs_approved" ? "bg-green-100 text-green-700" : "bg-amber-100 text-amber-800"}`}>{r.status_label}</span>
                      </td>
                      <td className="px-3 py-2">
                        {r.stage === "dpgs_approved" && (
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
      {details && <Details r={details} onClose={() => setDetails(null)} />}
    </>
  );
}

export function RegistrationTrackingButton() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button onClick={() => setOpen(true)}
        className="inline-flex items-center gap-1.5 px-4 py-2 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl text-sm font-semibold hover:bg-[#E6F4F4]">
        <FileCheck2 size={15} /> Approved Registrations
      </button>
      {open && <TrackingModal onClose={() => setOpen(false)} />}
    </>
  );
}
