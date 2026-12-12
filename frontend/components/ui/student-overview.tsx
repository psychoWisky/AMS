"use client";
// View Details / View Committee for the Students page (BUSINESS_LOGIC.md AU.3) — read-only, from
// GET /students/{id}/overview (same scope as the list; personal fields are blank for roles that may not see them).
import Link from "next/link";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { ExternalLink, Loader2, X } from "lucide-react";
import { api } from "@/services/api";

interface Overview {
  full_name: string; email: string; student_roll: string | null; gender: string | null; session: string | null;
  college_name: string | null; program_name: string | null; department_name: string | null; academic_year: string | null;
  latest_semester: string | null; is_active: boolean; program_level: string | null;
  mobile: string | null; date_of_birth: string | null; blood_group: string | null; father_name: string | null; address: string | null;
  committee: { status_label: string | null; research_title: string | null;
               members: { role: string; name: string | null; department: string | null; accepted: boolean | null }[] } | null;
  workflows: { module: string; status: string | null }[];
  withdrawn_at: string | null; withdrawal_reason: string | null; can_withdraw: boolean;
  registrations: { semester: string; course_number: string; title: string; status: string }[];
  results: { semester: string | null; gpa: string | null; result_status: string }[];
  history: { module: string; title: string; state: string; events: { at: string | null; action: string; stage: string; by: string | null; remark: string | null }[] }[];
}

function Field({ label, value }: { label: string; value: string | null | undefined }) {
  return <div><p className="text-xs text-gray-500">{label}</p><p className="font-semibold text-gray-900">{value || "—"}</p></div>;
}

function Committee({ c }: { c: Overview["committee"] }) {
  if (!c) return <p className="text-sm text-gray-600">No Advisory Committee has been formed for this student yet.</p>;
  return (
    <div className="space-y-2">
      <p className="text-sm text-gray-700">Status: <span className="font-semibold">{c.status_label ?? "—"}</span>{c.research_title ? ` · ${c.research_title}` : ""}</p>
      <table className="w-full text-sm border border-gray-200 rounded-xl overflow-hidden">
        <thead className="bg-gray-50"><tr>{["Role", "Member", "Department / Institute", "Response"].map((h) => <th key={h} className="text-left px-3 py-2 font-semibold text-gray-600">{h}</th>)}</tr></thead>
        <tbody>
          {c.members.map((m, i) => (
            <tr key={i} className="border-t border-gray-100">
              <td className="px-3 py-2">{m.role}</td><td className="px-3 py-2">{m.name ?? "—"}</td><td className="px-3 py-2">{m.department ?? "—"}</td>
              <td className="px-3 py-2">{m.accepted === true ? "Accepted" : m.accepted === false ? "Declined" : "Pending"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function WithdrawalBox({ studentId, data, isUg }: { studentId: string; data: Overview; isUg: boolean }) {
  const qc = useQueryClient();
  const [reason, setReason] = useState("");
  const withdrawn = !!data.withdrawn_at;
  const act = useMutation({
    mutationFn: () => api.post(`/students/${studentId}/${withdrawn ? "restore" : "withdraw"}`, { reason }),
    onSuccess: () => {
      toast.success(withdrawn ? "Student restored." : "Student marked as withdrawn.");
      setReason("");
      qc.invalidateQueries({ queryKey: ["ams-student-overview", studentId] });
      qc.invalidateQueries({ queryKey: ["ams-students"] });
    },
    onError: (e: { response?: { data?: { detail?: unknown } } }) =>
      toast.error(typeof e.response?.data?.detail === "string" ? e.response.data.detail : "Could not update the student."),
  });
  const ask = withdrawn ? "Restore this student?" : `Mark this student as withdrawn? Their sign-in is blocked, ${isUg ? "" : "the Advisory Committee is released and "}all pending requests are frozen.`;
  return (
    <section className={`rounded-xl border p-4 space-y-2 ${withdrawn ? "border-amber-300 bg-amber-50" : "border-gray-200"}`}>
      {withdrawn && <p className="font-semibold text-amber-800">Withdrawn on {new Date(data.withdrawn_at as string).toLocaleDateString("en-IN")}: {data.withdrawal_reason}</p>}
      {data.can_withdraw && (
        <div className="flex flex-wrap items-center gap-2">
          <input value={reason} onChange={(e) => setReason(e.target.value)} aria-label="Reason"
            placeholder={withdrawn ? "Reason for restoring (optional)" : "Reason for withdrawal (required)"}
            className="flex-1 min-w-[220px] border border-gray-300 rounded-xl px-3 py-2 text-sm bg-white focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
          <button onClick={() => { if (confirm(ask)) act.mutate(); }} disabled={act.isPending || (!withdrawn && !reason.trim())}
            className={`px-4 py-2 rounded-xl text-sm font-semibold text-white disabled:opacity-50 ${withdrawn ? "bg-[#0D6E6E] hover:bg-[#178F8F]" : "bg-red-600 hover:bg-red-700"}`}>
            {withdrawn ? "Restore Student" : "Mark as Withdrawn"}
          </button>
        </div>
      )}
    </section>
  );
}

function Table({ heads, rows, empty }: { heads: string[]; rows: (string | null)[][]; empty: string }) {
  if (!rows.length) return <p className="text-sm text-gray-600">{empty}</p>;
  return (
    <div className="max-h-64 overflow-auto border border-gray-200 rounded-xl">
      <table className="w-full text-sm">
        <thead className="bg-gray-50 sticky top-0"><tr>{heads.map((h) => <th key={h} className="text-left px-3 py-2 font-semibold text-gray-600">{h}</th>)}</tr></thead>
        <tbody>{rows.map((r, i) => <tr key={i} className="border-t border-gray-100">{r.map((c, j) => <td key={j} className="px-3 py-2 capitalize">{c ?? "—"}</td>)}</tr>)}</tbody>
      </table>
    </div>
  );
}

export function StudentOverviewModal({ studentId, committeeOnly, onClose }: { studentId: string; committeeOnly: boolean; onClose: () => void }) {
  const { data, isLoading, isError } = useQuery<Overview>({
    queryKey: ["ams-student-overview", studentId],
    queryFn: async () => (await api.get(`/students/${studentId}/overview`)).data,
  });
  // Advisory Committee, PPW, Synopsis and Thesis are PG/PhD workflows: hidden for UG (Program.level). A null level is not assumed UG.
  const isUg = data?.program_level === "UG";
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4" onClick={onClose}>
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-3xl p-6 max-h-[90vh] overflow-y-auto space-y-5" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-3">
          <div>
            <h3 className="text-xl font-bold text-gray-900">{committeeOnly ? "Advisory Committee" : "Student Details"}</h3>
            {data && <p className="text-sm text-gray-600">{data.full_name} · <span className="font-mono">{data.student_roll ?? "—"}</span></p>}
          </div>
          <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
        </div>
        {isLoading ? <div className="flex justify-center py-10"><Loader2 className="animate-spin text-gray-600" /></div>
          : isError || !data ? <p className="text-red-600">Could not load the student.</p>
          : committeeOnly ? <Committee c={data.committee} /> : (
          <>
            {(data.can_withdraw || data.withdrawn_at) && <WithdrawalBox studentId={studentId} data={data} isUg={isUg} />}
            <section className="grid grid-cols-2 md:grid-cols-3 gap-4">
              <Field label="Email" value={data.email} />
              <Field label="Gender" value={data.gender} />
              <Field label="Status" value={data.withdrawn_at ? "Withdrawn" : data.is_active ? "Active" : "Inactive"} />
              <Field label="College" value={data.college_name} />
              <Field label="Programme" value={data.program_name} />
              <Field label="Department" value={data.department_name} />
              <Field label="Session" value={data.session} />
              <Field label="Academic Year" value={data.academic_year} />
              <Field label="Latest Semester" value={data.latest_semester} />
              {/* Personal fields are blank (null) for roles that may not see them (AU.4); hidden then. */}
              {data.mobile !== null && <Field label="Mobile" value={data.mobile} />}
              {data.date_of_birth !== null && <Field label="Date of Birth" value={data.date_of_birth} />}
              {data.blood_group !== null && <Field label="Blood Group" value={data.blood_group} />}
              {data.father_name !== null && <Field label="Father's Name" value={data.father_name} />}
              {data.address !== null && <div className="col-span-2 md:col-span-3"><Field label="Address" value={data.address} /></div>}
            </section>
            {!isUg && <section className="space-y-2">
              <h4 className="font-bold text-gray-800">Advisory Committee</h4>
              <Committee c={data.committee} />
            </section>}
            <section className="space-y-2">
              <h4 className="font-bold text-gray-800">Academic workflows</h4>
              <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                {data.workflows.filter((w) => !isUg || w.module === "Progress Report").map((w) => (
                  <div key={w.module} className="rounded-xl border border-gray-200 px-3 py-2">
                    <p className="text-xs text-gray-500">{w.module}</p><p className="font-semibold text-gray-900">{w.status ?? "Not started"}</p>
                  </div>
                ))}
              </div>
              <Link href={`/requests?tab=history&q=${encodeURIComponent(data.student_roll ?? data.full_name)}`}
                className="inline-flex items-center gap-1.5 text-sm font-semibold text-[#0D6E6E] hover:underline">
                <ExternalLink size={14} /> This student&apos;s requests in the Request Tracker
              </Link>
            </section>
            <section className="space-y-2">
              <h4 className="font-bold text-gray-800">Course registrations</h4>
              <Table heads={["Semester", "Course", "Title", "Status"]} empty="No course registrations."
                rows={data.registrations.map((r) => [r.semester, r.course_number, r.title, r.status])} />
            </section>
            <section className="space-y-2">
              <h4 className="font-bold text-gray-800">Published results</h4>
              <Table heads={["Semester", "GPA", "Result"]} empty="No published results."
                rows={data.results.map((r) => [r.semester, r.gpa, r.result_status.replaceAll("_", " ")])} />
            </section>
            <section className="space-y-2">
              <h4 className="font-bold text-gray-800">Approval history</h4>
              {data.history.length === 0 && <p className="text-sm text-gray-600">No requests yet.</p>}
              {data.history.map((h, i) => (
                <details key={i} className="rounded-xl border border-gray-200 px-3 py-2">
                  <summary className="cursor-pointer text-sm font-semibold text-gray-900">{h.module} — {h.state}</summary>
                  <div className="mt-2">
                    <Table heads={["Date", "Stage", "Action", "By", "Remark"]} empty="No actions recorded."
                      rows={h.events.map((e) => [e.at ? new Date(e.at).toLocaleDateString("en-IN") : null, e.stage, e.action, e.by, e.remark])} />
                  </div>
                </details>
              ))}
            </section>
          </>
        )}
      </div>
    </div>
  );
}
