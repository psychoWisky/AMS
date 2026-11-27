"use client";
// Super Admin: review the dependency alerts, then Deactivate / Delete a staff account, or decide an HOD's faculty
// deletion request (BUSINESS_LOGIC.md AO). The backend enforces every rule; this only presents them.
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { AlertTriangle, Loader2, Trash2, UserX, X, XCircle } from "lucide-react";
import { api } from "@/services/api";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";

export interface DeletionRequest {
  id: string; faculty_id: string | null; faculty_name: string; faculty_email: string; department_name: string | null;
  requested_by: string | null; reason: string; status: "pending" | "approved" | "rejected" | "cancelled";
  decision: "deactivated" | "deleted" | null; decision_remark: string | null; decided_by: string | null;
  decided_at: string | null; created_at: string | null;
}
interface Impact {
  user_id: string; name: string; email: string; is_active: boolean;
  roles: { role: string; department_name: string | null }[];
  blocking: { label: string; count: number; details: string[] }[];
  records: { label: string; count: number }[];
  total_records: number; can_deactivate: boolean; can_delete: boolean; delete_blocked_reasons: string[];
}

function errorMessage(e: unknown, fallback: string): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  return typeof detail === "string" ? detail : fallback;
}

export function RemovalModal({ userId, request, onClose }: { userId: string; request?: DeletionRequest; onClose: () => void }) {
  const qc = useQueryClient();
  const [confirm, setConfirm] = useState<"deactivate" | "delete" | null>(null);
  const [remark, setRemark] = useState("");
  const { data: impact, isLoading, error } = useQuery<Impact>({
    queryKey: ["ams-removal-impact", userId],
    queryFn: async () => (await api.get(`/auth/users/${userId}/removal-impact`)).data,
  });
  const act = useMutation({
    mutationFn: async (action: "deactivate" | "delete" | "reject") => {
      if (request) return api.post(`/faculty-deletion-requests/${request.id}/decide`, { action, remark: remark.trim() || null });
      return action === "delete" ? api.delete(`/auth/users/${userId}`) : api.patch(`/auth/users/${userId}`, { is_active: false });
    },
    onSuccess: (_r, action) => {
      toast.success(action === "delete" ? "Account deleted." : action === "deactivate" ? "Account deactivated." : "Request rejected.");
      qc.invalidateQueries({ queryKey: ["ams-users"] });
      qc.invalidateQueries({ queryKey: ["ams-faculty-deletion-requests"] });
      onClose();
    },
    onError: (e) => { setConfirm(null); toast.error(errorMessage(e, "The action failed.")); },
  });

  return (
    <>
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4" onClick={onClose}>
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-2xl p-6 max-h-[90vh] overflow-y-auto space-y-4" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 className="text-xl font-bold text-gray-900">{request ? "Faculty deletion request" : "Remove account"}</h3>
            <p className="text-sm text-gray-600">{impact ? `${impact.name} · ${impact.email}` : request?.faculty_name}</p>
          </div>
          <button onClick={onClose} aria-label="Close" className="text-gray-400 hover:text-gray-700"><X size={20} /></button>
        </div>

        {request && (
          <div className="rounded-xl bg-gray-50 border border-gray-200 p-4 text-sm">
            <p className="font-semibold text-gray-800">Requested by {request.requested_by ?? "—"}{request.department_name ? ` (HOD, ${request.department_name})` : ""}</p>
            <p className="text-gray-800 whitespace-pre-wrap mt-1"><span className="font-semibold">Reason:</span> {request.reason}</p>
          </div>
        )}

        {isLoading ? <div className="py-8 flex justify-center"><Loader2 className="animate-spin text-gray-500" /></div>
          : error || !impact ? <p className="text-red-700 text-sm">{errorMessage(error, "Could not load the dependency check.")}</p>
          : (
            <>
              <section className="space-y-1">
                <h4 className="font-semibold text-gray-800">Roles held</h4>
                <p className="text-sm text-gray-700">{impact.roles.length ? impact.roles.map((r) => `${r.role.replace(/_/g, " ")}${r.department_name ? ` (${r.department_name})` : ""}`).join(", ") : "—"}</p>
              </section>

              <section className="rounded-xl border border-red-200 bg-red-50 p-4 space-y-2">
                <h4 className="font-semibold text-red-800 flex items-center gap-2"><XCircle size={16} /> Blocking dependencies — current work</h4>
                {impact.blocking.length === 0 ? <p className="text-sm text-red-900">None.</p> : (
                  <ul className="text-sm text-red-900 space-y-1 list-disc pl-5">
                    {impact.blocking.map((b) => (
                      <li key={b.label}><span className="font-semibold">{b.label}: {b.count}</span>{b.details.length > 0 && <span> — {b.details.join(", ")}</span>}</li>
                    ))}
                  </ul>
                )}
                {impact.blocking.length > 0 && <p className="text-xs text-red-800">Reassign this work before the account can be deactivated or deleted.</p>}
              </section>

              <section className="rounded-xl border border-amber-200 bg-amber-50 p-4 space-y-2">
                <h4 className="font-semibold text-amber-900 flex items-center gap-2"><AlertTriangle size={16} /> Associated records — history ({impact.total_records})</h4>
                {impact.records.length === 0 ? <p className="text-sm text-amber-900">None. The account can be deleted permanently.</p> : (
                  <>
                    <ul className="text-sm text-amber-900 space-y-0.5 list-disc pl-5">
                      {impact.records.map((r) => <li key={r.label}>{r.label}: {r.count}</li>)}
                    </ul>
                    <p className="text-xs text-amber-800">Accounts with history can only be deactivated, so the records keep their author.</p>
                  </>
                )}
              </section>

              {request && (
                <div>
                  <label className="block text-sm font-semibold text-gray-700 mb-1" htmlFor="removal-remark">Remark (required to reject)</label>
                  <textarea id="removal-remark" rows={3} value={remark} onChange={(e) => setRemark(e.target.value)}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
              )}

              {!impact.can_delete && impact.delete_blocked_reasons.length > 0 && (
                <p className="text-xs text-gray-600">Delete unavailable: {impact.delete_blocked_reasons.join(" ")}</p>
              )}
              <div className="flex flex-wrap justify-end gap-2 pt-2 border-t border-gray-100">
                {request && (
                  <button onClick={() => act.mutate("reject")} disabled={!remark.trim() || act.isPending}
                    className="px-4 py-2 border border-gray-300 rounded-xl text-sm font-semibold text-gray-700 hover:bg-gray-50 disabled:opacity-50">Reject request</button>
                )}
                <button onClick={() => setConfirm("deactivate")} disabled={!impact.can_deactivate || act.isPending}
                  className="flex items-center gap-1.5 px-4 py-2 bg-amber-600 text-white rounded-xl text-sm font-semibold hover:bg-amber-700 disabled:opacity-40">
                  <UserX size={15} /> Deactivate
                </button>
                <button onClick={() => setConfirm("delete")} disabled={!impact.can_delete || act.isPending}
                  className="flex items-center gap-1.5 px-4 py-2 bg-red-600 text-white rounded-xl text-sm font-semibold hover:bg-red-700 disabled:opacity-40">
                  <Trash2 size={15} /> Delete permanently
                </button>
              </div>
            </>
          )}
      </div>
    </div>
      {confirm && impact && (
        <ConfirmDialog
          title={confirm === "delete" ? "Delete account permanently?" : "Deactivate account?"}
          message={confirm === "delete"
            ? `${impact.name} will be permanently deleted. This cannot be undone.`
            : `${impact.name} will no longer be able to log in. Their records are kept and the account can be reactivated later.`}
          confirmLabel={confirm === "delete" ? "Yes, Delete" : "Yes, Deactivate"}
          confirmClassName={confirm === "delete" ? "bg-red-600 hover:bg-red-700 text-white" : "bg-amber-600 hover:bg-amber-700 text-white"}
          onConfirm={() => act.mutate(confirm)} onCancel={() => setConfirm(null)} />
      )}
    </>
  );
}

export function DeletionRequestsPanel() {
  const [reviewing, setReviewing] = useState<DeletionRequest | null>(null);
  const { data: pending = [] } = useQuery<DeletionRequest[]>({
    queryKey: ["ams-faculty-deletion-requests", "pending"],
    queryFn: async () => (await api.get("/faculty-deletion-requests", { params: { status: "pending" } })).data,
  });
  if (pending.length === 0) return null;
  return (
    <div className="mb-5 rounded-2xl border border-amber-300 bg-amber-50 p-4">
      <h2 className="font-bold text-amber-900 mb-2">Faculty deletion requests from HODs ({pending.length})</h2>
      <div className="space-y-2">
        {pending.map((r) => (
          <div key={r.id} className="flex flex-wrap items-center justify-between gap-2 bg-white rounded-xl border border-amber-200 px-4 py-2.5">
            <div className="text-sm">
              <p className="font-semibold text-gray-900">{r.faculty_name} <span className="font-normal text-gray-500">· {r.department_name ?? "—"} · requested by {r.requested_by ?? "—"}</span></p>
              <p className="text-gray-700 line-clamp-1">{r.reason}</p>
            </div>
            <button onClick={() => setReviewing(r)} disabled={!r.faculty_id}
              className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F] disabled:opacity-50">Review</button>
          </div>
        ))}
      </div>
      {reviewing?.faculty_id && <RemovalModal userId={reviewing.faculty_id} request={reviewing} onClose={() => setReviewing(null)} />}
    </div>
  );
}
