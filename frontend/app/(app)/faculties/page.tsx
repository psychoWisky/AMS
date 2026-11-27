"use client";
import { useState } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/services/api";
import { toast } from "sonner";
import { UserCog, Plus, Search, Loader2, Mail, Upload, Pencil, UserMinus, Building2 } from "lucide-react";
import { UserBulkUploadModal } from "@/components/ui/user-bulk-upload-modal";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useActiveDepartmentId, useUser } from "@/stores/auth.store";
import type { DeletionRequest } from "@/components/ui/user-removal";
import { AddFromOtherCollegeModal, apiError, type MembershipRequest } from "@/components/ui/faculty-membership";

interface Faculty {
  id: string; email: string; full_name: string; title: string | null;
  designation: string | null; mobile: string | null;
  first_name?: string | null; middle_name?: string | null; last_name?: string | null;
  employee_id?: string | null; date_of_birth?: string | null; gender?: string | null;
  blood_group?: string | null; father_name?: string | null; address?: string | null;
  college_id?: string | null;
  department_id?: string | null;        // HOME department
  department_name?: string | null;
  home_college_name?: string | null;    // College/Outstation of the home department
}
interface DesignationOpt { id: string; name: string; is_active: boolean; sort_order?: number | null; }
interface CollegeOpt { id: string; name: string; }

const TITLES = ["Dr.", "Mr", "Mrs", "Miss"];
const GENDERS = ["Male", "Female", "Other"];
const BLOOD_GROUPS = ["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"];

const EMPTY_FORM = {
  title: "Dr.", first_name: "", middle_name: "", last_name: "",
  date_of_birth: "", gender: "", email: "", mobile: "",
  designation: "", address: "",
};

// HOD: Edit Faculty (own department only) — same field set Super Admin
// edits via the Users page, minus role/department_id/is_active (an HOD can
// never reassign a faculty's role or department, or deactivate them) and
// minus abc_id (student-only, student-viewable-only). Posts to
// PATCH /auth/faculty/{id}, a separate endpoint from Super Admin's own
// PATCH /auth/users/{id} — the backend independently enforces the
// own-department-only, Faculty-only scope regardless of this form's state.
const EMPTY_EDIT_FORM = {
  email: "", first_name: "", middle_name: "", last_name: "", designation: "", mobile: "",
  title: "", employee_id: "", date_of_birth: "", gender: "", blood_group: "", father_name: "",
  address: "", college_id: "",
};

const REQUEST_STATUS: Record<string, string> = {
  pending: "Pending with Super Admin", approved: "Approved", rejected: "Rejected", cancelled: "Cancelled",
};

export default function FacultiesPage() {
  const qc = useQueryClient();
  const me = useUser();
  const activeDeptId = useActiveDepartmentId();
  // Faculty added from another College/Outstation (BUSINESS_LOGIC.md AP): their HOME department is elsewhere, so this
  // HOD sees them read-only and can only ask the Super Admin to remove them from the department.
  const isAdded = (f: Faculty) => !!f.department_id && f.department_id !== activeDeptId;
  const [showAddOther, setShowAddOther] = useState(false);
  const [memberRemoveTarget, setMemberRemoveTarget] = useState<Faculty | null>(null);
  const [memberRemark, setMemberRemark] = useState("");
  const [cancelMembership, setCancelMembership] = useState<MembershipRequest | null>(null);
  const { data: membershipRequests = [] } = useQuery<MembershipRequest[]>({
    queryKey: ["ams-faculty-membership-requests", "hod"],
    queryFn: async () => (await api.get("/faculty-membership/requests")).data,
  });
  const pendingMembership = new Map(membershipRequests.filter((r) => r.status === "pending").map((r) => [r.faculty_id, r]));
  const requestMemberRemoval = useMutation({
    mutationFn: () => api.post("/faculty-membership/requests", { kind: "remove", faculty_id: memberRemoveTarget?.id, remark: memberRemark.trim() }),
    onSuccess: () => {
      toast.success("Request sent to the Super Admin.");
      setMemberRemoveTarget(null); setMemberRemark("");
      qc.invalidateQueries({ queryKey: ["ams-faculty-membership-requests"] });
    },
    onError: (e) => toast.error(apiError(e, "Could not send the request.")),
  });
  const cancelMembershipRequest = useMutation({
    mutationFn: (id: string) => api.post(`/faculty-membership/requests/${id}/cancel`),
    onSuccess: () => { toast.success("Request cancelled."); setCancelMembership(null); qc.invalidateQueries({ queryKey: ["ams-faculty-membership-requests"] }); },
    onError: () => { setCancelMembership(null); toast.error("Could not cancel the request."); },
  });
  // Designation-wise order (Super Admin sets each designation's display order in Administration).
  const { data: allDesignations = [] } = useQuery<DesignationOpt[]>({
    queryKey: ["ams-all-designations"],
    queryFn: async () => (await api.get("/admin/designations")).data,
  });
  // Faculty removal requests (BUSINESS_LOGIC.md AO) — the HOD requests, the Super Admin decides.
  const [removeTarget, setRemoveTarget] = useState<Faculty | null>(null);
  const [removeReason, setRemoveReason] = useState("");
  const [cancelTarget, setCancelTarget] = useState<DeletionRequest | null>(null);
  const { data: removalRequests = [] } = useQuery<DeletionRequest[]>({
    queryKey: ["ams-faculty-deletion-requests", "hod"],
    queryFn: async () => (await api.get("/faculty-deletion-requests")).data,
  });
  const pendingByFaculty = new Map(removalRequests.filter((r) => r.status === "pending" && r.faculty_id).map((r) => [r.faculty_id as string, r]));
  const requestRemoval = useMutation({
    mutationFn: () => api.post("/faculty-deletion-requests", { faculty_id: removeTarget?.id, reason: removeReason.trim() }),
    onSuccess: () => {
      toast.success("Removal request sent to the Super Admin.");
      setRemoveTarget(null); setRemoveReason("");
      qc.invalidateQueries({ queryKey: ["ams-faculty-deletion-requests"] });
    },
    onError: (e: unknown) => toast.error((e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "Could not send the request."),
  });
  const cancelRemoval = useMutation({
    mutationFn: (id: string) => api.post(`/faculty-deletion-requests/${id}/cancel`),
    onSuccess: () => { toast.success("Request cancelled."); setCancelTarget(null); qc.invalidateQueries({ queryKey: ["ams-faculty-deletion-requests"] }); },
    onError: () => { setCancelTarget(null); toast.error("Could not cancel the request."); },
  });
  const [search, setSearch] = useState("");
  const [showCreate, setShowCreate] = useState(false);
  const [showBulkUpload, setShowBulkUpload] = useState(false);
  const [form, setForm] = useState(EMPTY_FORM);
  const [editingFaculty, setEditingFaculty] = useState<Faculty | null>(null);
  const [editForm, setEditForm] = useState(EMPTY_EDIT_FORM);

  const { data: faculty = [], isLoading } = useQuery<Faculty[]>({
    queryKey: ["ams-hod-faculty"],
    queryFn: async () => (await api.get("/auth/users", { params: { role: "faculty" } })).data,
  });

  const { data: colleges = [] } = useQuery<CollegeOpt[]>({
    queryKey: ["ams-colleges-active"],
    queryFn: async () => (await api.get("/admin/colleges")).data,
    enabled: !!editingFaculty,
  });

  // Designation-management task — Super Admin-managed master data replaces the
  // previously hardcoded 3-value list; only active designations are offered here.
  // The HOD Add Faculty form is selection-only — no create/edit/delete controls.
  const { data: designations = [], isLoading: designationsLoading, isError: designationsError } = useQuery<DesignationOpt[]>({
    queryKey: ["ams-active-designations"],
    queryFn: async () => (await api.get("/admin/designations", { params: { active: true } })).data,
    enabled: showCreate || !!editingFaculty,
  });

  const createFaculty = useMutation({
    mutationFn: () => api.post("/auth/faculty", form),
    onSuccess: () => {
      // Bulk Upload SMTP timeout fix — credential email is now durably
      // queued (never sent synchronously in the request), so success here
      // always means "queued", not "sent"; `email_sent` no longer exists.
      toast.success("Faculty account created. Credential email queued for delivery.");
      qc.invalidateQueries({ queryKey: ["ams-hod-faculty"] });
      setShowCreate(false); setForm(EMPTY_FORM);
    },
    onError: (e: unknown) => toast.error((e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "Failed to create faculty."),
  });

  const updateFaculty = useMutation({
    mutationFn: () => api.patch(`/auth/faculty/${editingFaculty?.id}`, {
      email: editForm.email,
      first_name: editForm.first_name,
      middle_name: editForm.middle_name || null,
      last_name: editForm.last_name,
      designation: editForm.designation || null,
      mobile: editForm.mobile || null,
      title: editForm.title || null,
      employee_id: editForm.employee_id || null,
      date_of_birth: editForm.date_of_birth || null,
      gender: editForm.gender || null,
      blood_group: editForm.blood_group || null,
      father_name: editForm.father_name || null,
      address: editForm.address || null,
      college_id: editForm.college_id || null,
    }),
    onSuccess: () => {
      toast.success("Faculty details updated.");
      qc.invalidateQueries({ queryKey: ["ams-hod-faculty"] });
      closeEdit();
    },
    onError: (e: unknown) => toast.error((e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "Failed to update faculty."),
  });

  const openEdit = (f: Faculty) => {
    setEditForm({
      email: f.email, first_name: f.first_name ?? "", middle_name: f.middle_name ?? "", last_name: f.last_name ?? "",
      designation: f.designation ?? "", mobile: f.mobile ?? "", title: f.title ?? "", employee_id: f.employee_id ?? "",
      date_of_birth: f.date_of_birth ?? "", gender: f.gender ?? "", blood_group: f.blood_group ?? "",
      father_name: f.father_name ?? "", address: f.address ?? "", college_id: f.college_id ?? "",
    });
    setEditingFaculty(f);
  };
  const closeEdit = () => { setEditingFaculty(null); setEditForm(EMPTY_EDIT_FORM); };

  const filtered = faculty.filter((f) =>
    !search || f.full_name.toLowerCase().includes(search.toLowerCase()) || f.email.toLowerCase().includes(search.toLowerCase())
  );
  // Groups in designation display order (no order / unknown designation / none last), names A–Z within each.
  const orderOf = new Map(allDesignations.map((d) => [d.name.toLowerCase(), d.sort_order ?? Number.MAX_SAFE_INTEGER]));
  const groupKey = (f: Faculty) => f.designation?.trim() || "No designation";
  const rank = (name: string) => name === "No designation" ? Number.MAX_SAFE_INTEGER + 1 : orderOf.get(name.toLowerCase()) ?? Number.MAX_SAFE_INTEGER;
  const groups = [...new Set(filtered.map(groupKey))]
    .sort((a, b) => rank(a) - rank(b) || a.localeCompare(b))
    .map((name) => ({ name, members: filtered.filter((f) => groupKey(f) === name).sort((a, b) => a.full_name.localeCompare(b.full_name)) }));
  const ordered = groups.flatMap((g) => g.members);

  function submit() {
    if (!form.first_name || !form.last_name || !form.email || !form.date_of_birth || !form.gender || !form.mobile || !form.address || !form.designation) {
      toast.error("Please fill in all required fields.");
      return;
    }
    createFaculty.mutate();
  }

  return (
    <div className="p-6 w-full">
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><UserCog size={24} className="text-[#0D6E6E]" />Faculties</h1>
          <p className="text-gray-700 text-base mt-1">Faculty members in your department</p>
        </div>
        <div className="flex items-center gap-2">
          {/* Bulk Faculty/User Excel Upload task (this revision) — HOD-scoped;
              the backend independently enforces this endpoint to HOD only
              and forces role=FACULTY/department=this HOD's own department
              regardless of the Excel file's contents. */}
          <button onClick={() => setShowBulkUpload(true)}
            className="flex items-center gap-2 px-4 py-2.5 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl font-semibold text-base hover:bg-[#E6F4F4]">
            <Upload size={16} /> Bulk Upload
          </button>
          <button onClick={() => setShowAddOther(true)}
            className="flex items-center gap-2 px-4 py-2.5 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl font-semibold text-base hover:bg-[#E6F4F4]">
            <Building2 size={16} /> Add from other College/Outstation
          </button>
          <button onClick={() => setShowCreate(true)}
            className="flex items-center gap-2 px-4 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-semibold text-base hover:bg-[#178F8F]">
            <Plus size={16} /> Add Faculty
          </button>
        </div>
      </div>

      <div className="relative max-w-xs mb-4">
        <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-600" />
        <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search faculty…"
          className="w-full pl-9 pr-4 py-2.5 border border-gray-200 rounded-xl text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
      </div>

      <div className="bg-white rounded-2xl border border-gray-200 overflow-auto max-h-[65vh]">
        {isLoading ? (
          <div className="flex items-center justify-center py-16 text-gray-600"><Loader2 className="animate-spin mr-2" />Loading…</div>
        ) : filtered.length === 0 ? (
          <div className="text-center py-16 text-gray-600"><UserCog size={40} className="mx-auto mb-3 opacity-30" /><p>No faculty found in your department yet.</p></div>
        ) : (
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-b border-gray-200 sticky top-0 z-10">
              <tr>{["Sl No", "Name", "Email", "Designation", "Mobile", "Action"].map((h) => (
                <th key={h} className="text-left px-4 py-3 font-semibold text-gray-700">{h}</th>
              ))}</tr>
            </thead>
            <tbody>
              {groups.map((g) => [
                <tr key={`g-${g.name}`} className="bg-[#E6F4F4]/60 border-y border-gray-200">
                  <td colSpan={6} className="px-4 py-2 font-bold text-[#0D6E6E]">{g.name} <span className="font-normal text-gray-600">({g.members.length})</span></td>
                </tr>,
                ...g.members.map((f) => {
                  const added = isAdded(f);
                  const membership = pendingMembership.get(f.id);
                  return (
                    <tr key={f.id} className="bg-white border-b border-gray-50">
                      <td className="px-4 py-3 text-gray-600">{ordered.indexOf(f) + 1}</td>
                      <td className="px-4 py-3">
                        <p className="font-medium text-gray-900">{f.title ? `${f.title} ` : ""}{f.full_name}</p>
                        {added && <span className="inline-block mt-0.5 px-1.5 py-0.5 rounded bg-sky-100 text-sky-800 text-xs font-semibold">From {f.home_college_name ?? "another College/Outstation"} · {f.department_name ?? "—"}</span>}
                      </td>
                      <td className="px-4 py-3 text-gray-700">{f.email}</td>
                      <td className="px-4 py-3 text-gray-700">{f.designation ?? "—"}</td>
                      <td className="px-4 py-3 text-gray-700">{f.mobile ?? "—"}</td>
                      <td className="px-4 py-3">
                        <div className="flex items-center gap-1">
                          {added ? (
                            membership ? (
                              <>
                                <span className="px-2 py-0.5 rounded bg-amber-100 text-amber-800 text-xs font-semibold">Removal from department requested</span>
                                <button onClick={() => setCancelMembership(membership)} className="px-2 py-1 text-xs font-semibold text-gray-600 hover:underline">Cancel</button>
                              </>
                            ) : (
                              <button onClick={() => { setMemberRemoveTarget(f); setMemberRemark(""); }} title="Request removal from your department (decided by the Super Admin)"
                                className="p-1.5 text-red-600 hover:bg-red-50 rounded-lg"><UserMinus size={16} /></button>
                            )
                          ) : (
                            <>
                              <button onClick={() => openEdit(f)} title="Edit faculty" className="p-1.5 text-gray-600 hover:bg-gray-100 rounded-lg"><Pencil size={16} /></button>
                              {pendingByFaculty.has(f.id) ? (
                                <>
                                  <span className="px-2 py-0.5 rounded bg-amber-100 text-amber-800 text-xs font-semibold">Removal requested</span>
                                  <button onClick={() => setCancelTarget(pendingByFaculty.get(f.id)!)} className="px-2 py-1 text-xs font-semibold text-gray-600 hover:underline">Cancel</button>
                                </>
                              ) : f.id !== me?.id && (
                                <button onClick={() => { setRemoveTarget(f); setRemoveReason(""); }} title="Request removal (decided by the Super Admin)"
                                  className="p-1.5 text-red-600 hover:bg-red-50 rounded-lg"><UserMinus size={16} /></button>
                              )}
                            </>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                }),
              ])}
            </tbody>
          </table>
        )}
      </div>

      {removalRequests.length > 0 && (
        <div className="mt-6 bg-white rounded-2xl border border-gray-200 overflow-auto">
          <h2 className="px-4 pt-4 pb-2 font-bold text-gray-900">Faculty removal requests</h2>
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-y border-gray-200">
              <tr>{["Faculty", "Reason", "Status", "Super Admin remark", "Requested"].map((h) => (
                <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-700">{h}</th>
              ))}</tr>
            </thead>
            <tbody>
              {removalRequests.map((r) => (
                <tr key={r.id} className="border-b border-gray-50 last:border-0 align-top">
                  <td className="px-4 py-2.5 font-medium text-gray-900">{r.faculty_name}</td>
                  <td className="px-4 py-2.5 text-gray-700 whitespace-pre-wrap">{r.reason}</td>
                  <td className="px-4 py-2.5">{REQUEST_STATUS[r.status] ?? r.status}{r.decision ? ` — account ${r.decision}` : ""}</td>
                  <td className="px-4 py-2.5 text-gray-700">{r.decision_remark ?? "—"}</td>
                  <td className="px-4 py-2.5 text-gray-500">{r.created_at ? new Date(r.created_at).toLocaleDateString() : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {membershipRequests.length > 0 && (
        <div className="mt-6 bg-white rounded-2xl border border-gray-200 overflow-auto">
          <h2 className="px-4 pt-4 pb-2 font-bold text-gray-900">Faculty from other Colleges/Outstations — requests</h2>
          <table className="w-full text-sm">
            <thead className="bg-gray-50 border-y border-gray-200">
              <tr>{["Request", "Faculty", "College/Outstation", "Remark", "Status", "Super Admin remark", "Requested"].map((h) => (
                <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-700">{h}</th>
              ))}</tr>
            </thead>
            <tbody>
              {membershipRequests.map((r) => (
                <tr key={r.id} className="border-b border-gray-50 last:border-0 align-top">
                  <td className="px-4 py-2.5">{r.kind === "add" ? "Add" : "Remove"}</td>
                  <td className="px-4 py-2.5 font-medium text-gray-900">{r.faculty_name ?? "—"}</td>
                  <td className="px-4 py-2.5 text-gray-700">{r.faculty_home_college ?? "—"}</td>
                  <td className="px-4 py-2.5 text-gray-700 whitespace-pre-wrap">{r.remark}</td>
                  <td className="px-4 py-2.5">{REQUEST_STATUS[r.status] ?? r.status}</td>
                  <td className="px-4 py-2.5 text-gray-700">{r.decision_remark ?? "—"}</td>
                  <td className="px-4 py-2.5 text-gray-500">{r.created_at ? new Date(r.created_at).toLocaleDateString() : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {showAddOther && <AddFromOtherCollegeModal onClose={() => { setShowAddOther(false); qc.invalidateQueries({ queryKey: ["ams-faculty-membership-requests"] }); }} />}
      {memberRemoveTarget && (
        <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-lg p-6 space-y-3">
            <h3 className="text-xl font-bold">Remove {memberRemoveTarget.full_name} from your department</h3>
            <p className="text-sm text-gray-600">Only their Faculty role in your department is removed; their account and home department are not affected. The Super Admin decides.</p>
            <label className="block text-sm font-semibold text-gray-700" htmlFor="member-remark">Remark *</label>
            <textarea id="member-remark" rows={3} value={memberRemark} onChange={(e) => setMemberRemark(e.target.value)}
              className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
            <div className="flex gap-3 justify-end">
              <button onClick={() => setMemberRemoveTarget(null)} className="px-4 py-2 border border-gray-200 rounded-xl text-sm font-semibold text-gray-700 hover:bg-gray-50">Cancel</button>
              <button onClick={() => requestMemberRemoval.mutate()} disabled={!memberRemark.trim() || requestMemberRemoval.isPending}
                className="px-4 py-2 bg-red-600 text-white rounded-xl text-sm font-semibold hover:bg-red-700 disabled:opacity-50">
                {requestMemberRemoval.isPending ? "Sending…" : "Send request"}
              </button>
            </div>
          </div>
        </div>
      )}
      {cancelMembership && (
        <ConfirmDialog title="Cancel request?" message={`The request for ${cancelMembership.faculty_name ?? "this faculty member"} will be withdrawn.`}
          confirmLabel="Yes, Cancel Request" onConfirm={() => cancelMembershipRequest.mutate(cancelMembership.id)} onCancel={() => setCancelMembership(null)} />
      )}

      {removeTarget && (
        <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-lg p-6 space-y-3">
            <h3 className="text-xl font-bold">Request removal of {removeTarget.full_name}</h3>
            <p className="text-sm text-gray-600">The Super Admin reviews the request and the faculty member&apos;s current work and records, then deactivates or deletes the account, or rejects the request.</p>
            <label className="block text-sm font-semibold text-gray-700" htmlFor="removal-reason">Reason *</label>
            <textarea id="removal-reason" rows={4} value={removeReason} onChange={(e) => setRemoveReason(e.target.value)}
              placeholder="Why should this faculty member be removed?"
              className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
            <div className="flex gap-3 justify-end">
              <button onClick={() => setRemoveTarget(null)} className="px-4 py-2 border border-gray-200 rounded-xl text-sm font-semibold text-gray-700 hover:bg-gray-50">Cancel</button>
              <button onClick={() => requestRemoval.mutate()} disabled={!removeReason.trim() || requestRemoval.isPending}
                className="px-4 py-2 bg-red-600 text-white rounded-xl text-sm font-semibold hover:bg-red-700 disabled:opacity-50">
                {requestRemoval.isPending ? "Sending…" : "Send request"}
              </button>
            </div>
          </div>
        </div>
      )}
      {cancelTarget && (
        <ConfirmDialog title="Cancel removal request?" message={`The request to remove ${cancelTarget.faculty_name} will be withdrawn.`}
          confirmLabel="Yes, Cancel Request" onConfirm={() => cancelRemoval.mutate(cancelTarget.id)} onCancel={() => setCancelTarget(null)} />
      )}

      {showCreate && (
        <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-lg p-6 max-h-[90vh] overflow-y-auto">
            <h3 className="text-xl font-bold mb-1">Add Faculty</h3>
            <p className="text-sm text-gray-600 mb-4">
              The faculty account will be created in your department. An email with login details will be sent to the AVFU email address.
            </p>
            <div className="space-y-3">
              <div className="grid grid-cols-3 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Sur Name *</label>
                  <select value={form.title} onChange={(e) => setForm((f) => ({ ...f, title: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-2 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                    {TITLES.map((t) => <option key={t} value={t}>{t}</option>)}
                  </select>
                </div>
                <div className="col-span-2">
                  <label className="block text-base font-semibold text-gray-700 mb-1">First Name *</label>
                  <input value={form.first_name} onChange={(e) => setForm((f) => ({ ...f, first_name: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Middle Name</label>
                  <input value={form.middle_name} onChange={(e) => setForm((f) => ({ ...f, middle_name: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Last Name *</label>
                  <input value={form.last_name} onChange={(e) => setForm((f) => ({ ...f, last_name: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">DOB *</label>
                  <input type="date" value={form.date_of_birth} onChange={(e) => setForm((f) => ({ ...f, date_of_birth: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Gender *</label>
                  <select value={form.gender} onChange={(e) => setForm((f) => ({ ...f, gender: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                    <option value="">Select…</option>
                    <option value="male">Male</option>
                    <option value="female">Female</option>
                    <option value="other">Other</option>
                  </select>
                </div>
              </div>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Email (AVFU) *</label>
                <input type="email" placeholder="name@avfu.ac.in" value={form.email} onChange={(e) => setForm((f) => ({ ...f, email: e.target.value }))}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Mobile No. *</label>
                  <input value={form.mobile} onChange={(e) => setForm((f) => ({ ...f, mobile: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Designation *</label>
                  <select value={form.designation} onChange={(e) => setForm((f) => ({ ...f, designation: e.target.value }))}
                    disabled={designationsLoading}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:bg-gray-50">
                    <option value="">{designationsLoading ? "Loading…" : "Select…"}</option>
                    {designations.map((d) => <option key={d.id} value={d.name}>{d.name}</option>)}
                  </select>
                  {designationsError && <p className="text-xs text-red-600 mt-1">Could not load designations. Please close and reopen this form.</p>}
                  {!designationsLoading && !designationsError && designations.length === 0 && (
                    <p className="text-xs text-amber-700 mt-1">No active designations available — contact a Super Admin.</p>
                  )}
                </div>
              </div>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Address *</label>
                <textarea value={form.address} onChange={(e) => setForm((f) => ({ ...f, address: e.target.value }))} rows={2}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
              </div>
              <p className="text-sm text-gray-600 flex items-center gap-1.5 bg-[#E6F4F4] text-[#0D6E6E] rounded-xl px-3 py-2">
                <Mail size={14} /> Initial password will be the AVFU email itself; the faculty must change it after first login.
              </p>
            </div>
            <div className="flex gap-3 mt-5">
              <button onClick={() => { setShowCreate(false); setForm(EMPTY_FORM); }} className="flex-1 py-2.5 border border-gray-200 rounded-xl text-base font-medium hover:bg-gray-50">Cancel</button>
              <button onClick={submit} disabled={createFaculty.isPending}
                className="flex-1 py-2.5 bg-[#0D6E6E] text-white rounded-xl text-base font-bold hover:bg-[#178F8F] disabled:opacity-60">
                {createFaculty.isPending ? "Creating…" : "Create Faculty Account"}
              </button>
            </div>
          </div>
        </div>
      )}

      {editingFaculty && (
        <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-lg p-6 max-h-[90vh] overflow-y-auto">
            <h3 className="text-xl font-bold mb-1">Edit Faculty</h3>
            <p className="text-sm text-gray-600 mb-4">{editingFaculty.full_name}</p>
            <div className="space-y-3">
              <div className="grid grid-cols-3 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Title</label>
                  <select value={editForm.title} onChange={(e) => setEditForm((f) => ({ ...f, title: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-2 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                    <option value="">—</option>
                    {TITLES.map((t) => <option key={t} value={t}>{t}</option>)}
                  </select>
                </div>
                <div className="col-span-2">
                  <label className="block text-base font-semibold text-gray-700 mb-1">First Name *</label>
                  <input value={editForm.first_name} onChange={(e) => setEditForm((f) => ({ ...f, first_name: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Middle Name</label>
                  <input value={editForm.middle_name} onChange={(e) => setEditForm((f) => ({ ...f, middle_name: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Last Name *</label>
                  <input value={editForm.last_name} onChange={(e) => setEditForm((f) => ({ ...f, last_name: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
              </div>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Email (AVFU) *</label>
                <input type="email" value={editForm.email} onChange={(e) => setEditForm((f) => ({ ...f, email: e.target.value }))}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Mobile No.</label>
                  <input value={editForm.mobile} onChange={(e) => setEditForm((f) => ({ ...f, mobile: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Designation</label>
                  <select value={editForm.designation} onChange={(e) => setEditForm((f) => ({ ...f, designation: e.target.value }))}
                    disabled={designationsLoading}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:bg-gray-50">
                    <option value="">{designationsLoading ? "Loading…" : "Select…"}</option>
                    {designations.map((d) => <option key={d.id} value={d.name}>{d.name}</option>)}
                  </select>
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Employee ID</label>
                  <input value={editForm.employee_id} onChange={(e) => setEditForm((f) => ({ ...f, employee_id: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Date of Birth</label>
                  <input type="date" value={editForm.date_of_birth} onChange={(e) => setEditForm((f) => ({ ...f, date_of_birth: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Gender</label>
                  <select value={editForm.gender} onChange={(e) => setEditForm((f) => ({ ...f, gender: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                    <option value="">—</option>
                    {GENDERS.map((g) => <option key={g} value={g}>{g}</option>)}
                  </select>
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Blood Group</label>
                  <select value={editForm.blood_group} onChange={(e) => setEditForm((f) => ({ ...f, blood_group: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                    <option value="">—</option>
                    {BLOOD_GROUPS.map((g) => <option key={g} value={g}>{g}</option>)}
                  </select>
                </div>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Father&apos;s Name</label>
                  <input value={editForm.father_name} onChange={(e) => setEditForm((f) => ({ ...f, father_name: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">College/Outstation</label>
                  <select value={editForm.college_id} onChange={(e) => setEditForm((f) => ({ ...f, college_id: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                    <option value="">—</option>
                    {colleges.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
                  </select>
                </div>
              </div>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Address</label>
                <textarea value={editForm.address} onChange={(e) => setEditForm((f) => ({ ...f, address: e.target.value }))} rows={2}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
              </div>
            </div>
            <div className="flex gap-3 mt-5">
              <button onClick={closeEdit} className="flex-1 py-2.5 border border-gray-200 rounded-xl text-base font-medium hover:bg-gray-50">Cancel</button>
              <button onClick={() => updateFaculty.mutate()} disabled={updateFaculty.isPending || !editForm.first_name || !editForm.last_name || !editForm.email}
                className="flex-1 py-2.5 bg-[#0D6E6E] text-white rounded-xl text-base font-bold hover:bg-[#178F8F] disabled:opacity-60">
                {updateFaculty.isPending ? "Saving…" : "Save Changes"}
              </button>
            </div>
          </div>
        </div>
      )}

      {showBulkUpload && (
        <UserBulkUploadModal
          uploadUrl="/auth/faculty/bulk-upload"
          templateUrl="/auth/faculty/bulk-upload/template"
          templateFilename="ams_users_bulk_upload_template.xlsx"
          onClose={() => setShowBulkUpload(false)}
          onSuccess={(count, queued) => {
            toast.success(
              `${count} faculty account${count === 1 ? "" : "s"} created successfully.` +
              (queued > 0 ? ` ${queued} credential email(s) queued for delivery.` : ""),
            );
            qc.invalidateQueries({ queryKey: ["ams-hod-faculty"] });
            setShowBulkUpload(false);
          }}
        />
      )}
    </div>
  );
}
