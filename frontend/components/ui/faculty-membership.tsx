"use client";
// Faculty from another College/Outstation (BUSINESS_LOGIC.md AP): the HOD finds an existing AVFU faculty member and
// requests to add them to the department (or remove them again); the Super Admin approves or rejects. The backend
// enforces every rule; this only presents them.
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2, Search, X } from "lucide-react";
import { api } from "@/services/api";

export interface MembershipRequest {
  id: string; kind: "add" | "remove"; faculty_id: string; faculty_name: string | null; faculty_email: string | null;
  faculty_designation: string | null; faculty_home_department: string | null; faculty_home_college: string | null;
  department_name: string | null; requested_by: string | null; remark: string;
  status: "pending" | "approved" | "rejected" | "cancelled"; decision_remark: string | null;
  decided_by: string | null; decided_at: string | null; created_at: string | null;
}
interface Candidate {
  id: string; name: string; email: string; employee_id: string | null; designation: string | null;
  department_name: string | null; college_name: string; request_pending: boolean;
}

export function apiError(e: unknown, fallback: string): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  return typeof detail === "string" ? detail : fallback;
}

export function AddFromOtherCollegeModal({ onClose }: { onClose: () => void }) {
  const qc = useQueryClient();
  const [collegeId, setCollegeId] = useState("");
  const [departmentId, setDepartmentId] = useState("");
  const [search, setSearch] = useState("");
  const [picked, setPicked] = useState<Candidate | null>(null);
  const [remark, setRemark] = useState("");
  const { data: colleges = [] } = useQuery<{ id: string; name: string }[]>({
    queryKey: ["ams-colleges-active"],
    queryFn: async () => (await api.get("/admin/colleges")).data,
  });
  const { data: departments = [] } = useQuery<{ id: string; name: string }[]>({
    queryKey: ["ams-departments-by-college", collegeId],
    queryFn: async () => (await api.get("/departments", { params: collegeId ? { college_id: collegeId } : undefined })).data,
  });
  const { data: candidates = [], isLoading, error } = useQuery<Candidate[]>({
    queryKey: ["ams-membership-candidates", collegeId, departmentId, search],
    queryFn: async () => (await api.get("/faculty-membership/candidates", {
      params: { college_id: collegeId || undefined, department_id: departmentId || undefined, q: search.trim() || undefined },
    })).data,
  });
  const send = useMutation({
    mutationFn: () => api.post("/faculty-membership/requests", { kind: "add", faculty_id: picked?.id, remark: remark.trim() }),
    onSuccess: () => {
      toast.success("Request sent to the Super Admin.");
      setPicked(null); setRemark("");
      qc.invalidateQueries({ queryKey: ["ams-membership-candidates"] });
      qc.invalidateQueries({ queryKey: ["ams-faculty-membership-requests"] });
    },
    onError: (e) => toast.error(apiError(e, "Could not send the request.")),
  });

  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4" onClick={onClose}>
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-4xl p-6 max-h-[90vh] flex flex-col gap-4" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 className="text-xl font-bold text-gray-900">Add faculty from another College/Outstation</h3>
            <p className="text-sm text-gray-600">Existing AVFU faculty only. The Super Admin approves the request; the faculty member then reaches your department with Switch Role.</p>
          </div>
          <button onClick={onClose} aria-label="Close" className="text-gray-400 hover:text-gray-700"><X size={20} /></button>
        </div>
        <div className="flex flex-wrap gap-2">
          <select value={collegeId} onChange={(e) => { setCollegeId(e.target.value); setDepartmentId(""); }} aria-label="College/Outstation"
            className="border border-gray-300 rounded-xl px-3 py-2 text-sm">
            <option value="">All Colleges/Outstations</option>
            {colleges.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
          </select>
          <select value={departmentId} onChange={(e) => setDepartmentId(e.target.value)} aria-label="Department"
            className="border border-gray-300 rounded-xl px-3 py-2 text-sm max-w-xs">
            <option value="">All Departments</option>
            {departments.map((d) => <option key={d.id} value={d.id}>{d.name}</option>)}
          </select>
          <div className="relative flex-1 min-w-[200px]">
            <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-500" />
            <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Name, email or employee ID"
              className="w-full pl-8 pr-3 py-2 border border-gray-300 rounded-xl text-sm" />
          </div>
        </div>
        <div className="flex-1 overflow-auto border border-gray-200 rounded-xl">
          {isLoading ? <div className="py-10 flex justify-center"><Loader2 className="animate-spin text-gray-500" /></div>
            : error ? <p className="p-4 text-sm text-red-700">{apiError(error, "Could not load faculty.")}</p>
            : candidates.length === 0 ? <p className="p-6 text-center text-sm text-gray-500">No faculty from another College/Outstation match.</p>
            : (
              <table className="w-full text-sm">
                <thead className="bg-gray-50 sticky top-0"><tr>{["Name", "Designation", "Department", "College/Outstation", ""].map((h) => (
                  <th key={h} className="text-left px-3 py-2 font-semibold text-gray-700">{h}</th>))}</tr></thead>
                <tbody>
                  {candidates.map((c) => (
                    <tr key={c.id} className="border-t border-gray-100">
                      <td className="px-3 py-2"><p className="font-medium text-gray-900">{c.name}</p><p className="text-xs text-gray-500">{c.email}</p></td>
                      <td className="px-3 py-2 text-gray-700">{c.designation ?? "—"}</td>
                      <td className="px-3 py-2 text-gray-700">{c.department_name ?? "—"}</td>
                      <td className="px-3 py-2 text-gray-700">{c.college_name}</td>
                      <td className="px-3 py-2 text-right">
                        {c.request_pending ? <span className="text-xs font-semibold text-amber-700">Request pending</span> : (
                          <button onClick={() => { setPicked(c); setRemark(""); }}
                            className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]">Request to add</button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
        </div>
        {picked && (
          <div className="border-t border-gray-100 pt-3 space-y-2">
            <p className="text-sm font-semibold text-gray-800">Add {picked.name} ({picked.college_name}) to your department</p>
            <textarea rows={2} value={remark} onChange={(e) => setRemark(e.target.value)} placeholder="Remark for the Super Admin (required)"
              aria-label="Remark" className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm" />
            <div className="flex justify-end gap-2">
              <button onClick={() => setPicked(null)} className="px-4 py-2 border border-gray-200 rounded-xl text-sm font-semibold text-gray-700 hover:bg-gray-50">Cancel</button>
              <button onClick={() => send.mutate()} disabled={!remark.trim() || send.isPending}
                className="px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F] disabled:opacity-50">
                {send.isPending ? "Sending…" : "Send request"}
              </button>
            </div>
          </div>
        )}
      </div>
    </div>
  );
}

export function MembershipRequestsPanel() {
  const qc = useQueryClient();
  const [rejecting, setRejecting] = useState<MembershipRequest | null>(null);
  const [remark, setRemark] = useState("");
  const { data: pending = [] } = useQuery<MembershipRequest[]>({
    queryKey: ["ams-faculty-membership-requests", "pending"],
    queryFn: async () => (await api.get("/faculty-membership/requests", { params: { status: "pending" } })).data,
  });
  const decide = useMutation({
    mutationFn: ({ r, action }: { r: MembershipRequest; action: "approve" | "reject" }) =>
      api.post(`/faculty-membership/requests/${r.id}/decide`, { action, remark: action === "reject" ? remark.trim() : null }),
    onSuccess: (_d, v) => {
      toast.success(v.action === "approve" ? "Request approved." : "Request rejected.");
      setRejecting(null); setRemark("");
      qc.invalidateQueries({ queryKey: ["ams-faculty-membership-requests"] });
      qc.invalidateQueries({ queryKey: ["ams-users"] });
    },
    onError: (e) => toast.error(apiError(e, "The action failed.")),
  });
  if (pending.length === 0) return null;
  return (
    <div className="mb-5 rounded-2xl border border-sky-300 bg-sky-50 p-4">
      <h2 className="font-bold text-sky-900 mb-2">Faculty membership requests — other College/Outstation ({pending.length})</h2>
      <div className="space-y-2">
        {pending.map((r) => (
          <div key={r.id} className="bg-white rounded-xl border border-sky-200 px-4 py-2.5 space-y-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-sm">
                <p className="font-semibold text-gray-900">
                  {r.kind === "add" ? "Add" : "Remove"} {r.faculty_name}
                  <span className="font-normal text-gray-500"> ({r.faculty_designation ?? "—"}, {r.faculty_home_department ?? "—"}, {r.faculty_home_college ?? "—"})</span>
                  {r.kind === "add" ? " to " : " from "}<span className="font-semibold">{r.department_name}</span>
                </p>
                <p className="text-gray-700">Requested by {r.requested_by ?? "—"}: {r.remark}</p>
              </div>
              <div className="flex gap-2">
                <button onClick={() => decide.mutate({ r, action: "approve" })} disabled={decide.isPending}
                  className="px-3 py-1.5 bg-green-600 text-white rounded-lg text-xs font-semibold hover:bg-green-700 disabled:opacity-50">Approve</button>
                <button onClick={() => { setRejecting(r); setRemark(""); }}
                  className="px-3 py-1.5 border border-gray-300 rounded-lg text-xs font-semibold text-gray-700 hover:bg-gray-50">Reject</button>
              </div>
            </div>
            {rejecting?.id === r.id && (
              <div className="flex gap-2">
                <input value={remark} onChange={(e) => setRemark(e.target.value)} placeholder="Reason for rejecting (required)" aria-label="Rejection remark"
                  className="flex-1 border border-gray-300 rounded-lg px-3 py-1.5 text-sm" />
                <button onClick={() => decide.mutate({ r, action: "reject" })} disabled={!remark.trim() || decide.isPending}
                  className="px-3 py-1.5 bg-red-600 text-white rounded-lg text-xs font-semibold hover:bg-red-700 disabled:opacity-50">Confirm reject</button>
              </div>
            )}
          </div>
        ))}
      </div>
    </div>
  );
}
