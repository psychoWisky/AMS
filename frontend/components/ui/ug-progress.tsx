"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2, X } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/services/api";
import { useRole } from "@/stores/auth.store";
import { UG_YEAR_LABELS } from "@/lib/ug";

// A UG student's CURRENT professional-year state (staff view): what is still owed (P course repeat, supplementary / Revised, Make-up, whole-year repeat), whether the student may
// progress, and every attempt (original, supplementary, make-up, repeat) - history is never overwritten; the latest approved result of a course is marked as current.
// Also the whole-year repeat usage against the limits (per professional year and over the lifecycle), any NCC still outstanding (it never blocks progression, but must be
// cleared before the internship) and the Super Admin's audited repeat-limit overrides.

interface Override { id: string; scope: "year" | "lifecycle"; professional_year: number | null; additional_repeats: number; reason: string; authorised_by: string | null; authorised_at: string | null; revoked_at: string | null; revoke_reason: string | null }
interface Repeats { per_year: Record<string, number>; total: number; year_limit: number; lifecycle_limit: number; enforced: boolean; blocked: Record<string, string>; overrides: Override[] }
interface Progress {
  professional_year: number | null; professional_year_label?: string; outcome: string; progression_allowed: boolean; f_count?: number; f_limit?: number;
  owed: { kind: string; label: string; course_number: string | null; reason: string }[];
  history: { course_number: string; academic_year: string | null; gradesheet_type: string; status: string; percent: string | null; grade_point: string | null; current: boolean }[];
  ncc_outstanding?: { professional_year: number; course_number: string | null }[];
  repeats?: Repeats;
}
const TYPE: Record<string, string> = { new: "New", revised: "Revised (supplementary)", make_up: "Make-up" };
const OUTCOME: Record<string, string> = { none: "Nothing finalised yet", pass: "Cleared", withheld: "Withheld — something is still owed", repeat_year: "The whole professional year must be repeated" };
const HIST_STATUS: Record<string, string> = { pass: "Pass", S: "Satisfactory", US: "Unsatisfactory" };
const YEARS = [1, 2, 3, 4];
const errText = (e: unknown, fallback = "The request failed.") => {
  const d = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d) && d[0]?.msg) return String(d[0].msg);
  return fallback;
};
const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString("en-IN", { timeZone: "Asia/Kolkata" }) : "—");
const field = "w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]";

function OverrideDialog({ studentId, onClose, onDone }: { studentId: string; onClose: () => void; onDone: () => void }) {
  const [scope, setScope] = useState<"year" | "lifecycle">("year");
  const [year, setYear] = useState("1");
  const [extra, setExtra] = useState("1");
  const [reason, setReason] = useState("");
  const create = useMutation({
    mutationFn: async () => (await api.post("/ug/repeat-overrides", { student_id: studentId, scope, ...(scope === "year" ? { professional_year: Number(year) } : {}), additional_repeats: Number(extra), reason: reason.trim() })).data,
    onSuccess: () => { toast.success("Repeat-limit override recorded."); onDone(); onClose(); },
    onError: (e) => toast.error(errText(e)),
  });
  return (
    <div className="fixed inset-0 bg-black/40 z-[60] flex items-center justify-center p-4" role="dialog">
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md p-6">
        <h3 className="text-xl font-bold text-gray-900 mb-1">Override repeat limit</h3>
        <p className="text-sm text-gray-700 mb-4">Allows additional whole-year repeat(s) for this student. The repeat count is never reset; the allowance grows. Audited with your reason.</p>
        <label className="block text-base font-semibold text-gray-700 mb-1">Scope</label>
        <select value={scope} onChange={(e) => setScope(e.target.value as "year" | "lifecycle")} className={field} aria-label="Scope">
          <option value="year">One professional year</option>
          <option value="lifecycle">Lifecycle (whole programme) limit</option>
        </select>
        {scope === "year" && (<>
          <label className="block text-base font-semibold text-gray-700 mb-1 mt-3">Professional year</label>
          <select value={year} onChange={(e) => setYear(e.target.value)} className={field} aria-label="Professional year">{YEARS.map((y) => <option key={y} value={y}>{UG_YEAR_LABELS[y]}</option>)}</select>
        </>)}
        <label className="block text-base font-semibold text-gray-700 mb-1 mt-3">Additional repeats</label>
        <select value={extra} onChange={(e) => setExtra(e.target.value)} className={field} aria-label="Additional repeats">{[1, 2, 3, 4].map((n) => <option key={n} value={n}>{n}</option>)}</select>
        <label className="block text-base font-semibold text-gray-700 mb-1 mt-3">Reason * <span className="text-sm font-normal text-gray-500">(at least 10 characters)</span></label>
        <textarea rows={3} value={reason} onChange={(e) => setReason(e.target.value)} className={`${field} resize-none`} />
        <div className="flex gap-3 mt-5">
          <button onClick={onClose} className="flex-1 py-2.5 border border-gray-200 rounded-xl font-medium hover:bg-gray-50">Cancel</button>
          <button onClick={() => create.mutate()} disabled={create.isPending || reason.trim().length < 10} className="flex-1 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-bold hover:bg-[#178F8F] disabled:opacity-60">{create.isPending ? "Saving…" : "Authorise"}</button>
        </div>
      </div>
    </div>
  );
}

function RevokeDialog({ override, onClose, onDone }: { override: Override; onClose: () => void; onDone: () => void }) {
  const [reason, setReason] = useState("");
  const revoke = useMutation({
    mutationFn: async () => (await api.post(`/ug/repeat-overrides/${override.id}/revoke`, { reason: reason.trim() })).data,
    onSuccess: () => { toast.success("Override revoked."); onDone(); onClose(); },
    onError: (e) => toast.error(errText(e)),
  });
  return (
    <div className="fixed inset-0 bg-black/40 z-[60] flex items-center justify-center p-4" role="dialog">
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md p-6">
        <h3 className="text-xl font-bold text-gray-900 mb-1">Revoke override</h3>
        <p className="text-sm text-gray-700 mb-3">{override.scope === "year" ? `${UG_YEAR_LABELS[override.professional_year ?? 0] ?? "Year"}` : "Lifecycle"} · +{override.additional_repeats} repeat(s)</p>
        <label className="block text-base font-semibold text-gray-700 mb-1">Reason * <span className="text-sm font-normal text-gray-500">(at least 10 characters)</span></label>
        <textarea rows={3} value={reason} onChange={(e) => setReason(e.target.value)} className={`${field} resize-none`} />
        <div className="flex gap-3 mt-5">
          <button onClick={onClose} className="flex-1 py-2.5 border border-gray-200 rounded-xl font-medium hover:bg-gray-50">Cancel</button>
          <button onClick={() => revoke.mutate()} disabled={revoke.isPending || reason.trim().length < 10} className="flex-1 py-2.5 bg-red-600 text-white rounded-xl font-bold hover:bg-red-700 disabled:opacity-60">{revoke.isPending ? "Revoking…" : "Revoke"}</button>
        </div>
      </div>
    </div>
  );
}

function RepeatsBlock({ studentId, r, canOverride, onChanged }: { studentId: string; r: Repeats; canOverride: boolean; onChanged: () => void }) {
  const [adding, setAdding] = useState(false);
  const [revoking, setRevoking] = useState<Override | null>(null);
  const blocked = Object.entries(r.blocked ?? {});
  return (
    <div className="mb-4 border border-gray-200 rounded-xl p-3" data-testid="ug-repeats">
      <div className="flex flex-wrap items-center justify-between gap-2 mb-2">
        <h3 className="font-bold text-gray-900">Whole-year repeats</h3>
        {canOverride && <button onClick={() => setAdding(true)} className="px-3 py-1.5 text-sm font-semibold text-[#0D6E6E] border border-[#0D6E6E] rounded-lg hover:bg-[#E6F4F4]">Override repeat limit</button>}
      </div>
      <p className="text-sm text-gray-800 mb-2">
        {YEARS.map((y) => `${UG_YEAR_LABELS[y]}: ${r.per_year?.[String(y)] ?? 0} / ${r.year_limit}`).join(" · ")} · <b>Lifecycle: {r.total} / {r.lifecycle_limit}</b>
        {!r.enforced && <span className="ml-2 text-xs text-gray-500">(limits are not enforced yet — report only)</span>}
      </p>
      {blocked.length > 0 && (
        <ul className="mb-2 text-sm text-red-700 list-disc ml-5">{blocked.map(([y, why]) => <li key={y}>{y === "lifecycle" ? "Lifecycle" : UG_YEAR_LABELS[Number(y)] ?? y}: {why}</li>)}</ul>
      )}
      {r.overrides.length > 0 && (
        <table className="w-full text-sm border border-gray-200 mt-2">
          <thead className="bg-gray-50"><tr>{["Scope", "Additional", "Reason", "Authorised", "Status", ...(canOverride ? [""] : [])].map((h) => <th key={h} className="px-2 py-1.5 text-left font-semibold text-gray-700">{h}</th>)}</tr></thead>
          <tbody>{r.overrides.map((o) => (
            <tr key={o.id} className="border-t border-gray-100">
              <td className="px-2 py-1.5">{o.scope === "year" ? UG_YEAR_LABELS[o.professional_year ?? 0] ?? "Year" : "Lifecycle"}</td>
              <td className="px-2 py-1.5">+{o.additional_repeats}</td>
              <td className="px-2 py-1.5">{o.reason}</td>
              <td className="px-2 py-1.5 text-xs">{when(o.authorised_at)}</td>
              <td className="px-2 py-1.5 text-xs">{o.revoked_at ? <span className="text-red-700">Revoked {when(o.revoked_at)}{o.revoke_reason ? ` — ${o.revoke_reason}` : ""}</span> : <span className="text-green-700 font-semibold">Active</span>}</td>
              {canOverride && <td className="px-2 py-1.5">{!o.revoked_at && <button onClick={() => setRevoking(o)} className="text-sm font-semibold text-red-700 hover:underline">Revoke</button>}</td>}
            </tr>
          ))}</tbody>
        </table>
      )}
      {adding && <OverrideDialog studentId={studentId} onClose={() => setAdding(false)} onDone={onChanged} />}
      {revoking && <RevokeDialog override={revoking} onClose={() => setRevoking(null)} onDone={onChanged} />}
    </div>
  );
}

export function UgProgressModal({ studentId, name, onClose }: { studentId: string; name: string; onClose: () => void }) {
  const qc = useQueryClient();
  const role = useRole();
  const { data, isLoading, isError } = useQuery<Progress>({ queryKey: ["ug-progress", studentId], queryFn: async () => (await api.get(`/ug/students/${studentId}/progress`)).data });
  const refresh = () => { qc.invalidateQueries({ queryKey: ["ug-progress", studentId] }); qc.invalidateQueries({ queryKey: ["ug-repeat-report"] }); };
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4" role="dialog">
      <div className="bg-white rounded-2xl w-full max-w-3xl max-h-[90vh] overflow-auto p-6">
        <div className="flex justify-between items-start mb-3">
          <h2 className="text-xl font-bold text-gray-900">Academic progress — {name}</h2>
          <button onClick={onClose} aria-label="Close"><X size={20} /></button>
        </div>
        {isLoading ? <div className="py-8 text-center text-gray-600"><Loader2 className="animate-spin inline mr-2" />Loading…</div> : isError || !data ? <p className="text-red-600">Could not load the progress.</p> : (
          <>
            <p className="text-gray-800">{data.professional_year_label ?? "No professional year assigned"} · <b>{OUTCOME[data.outcome] ?? data.outcome}</b>{data.f_limit != null && <> · F courses {data.f_count} (limit {data.f_limit})</>}</p>
            <p className={`mt-1 mb-3 text-sm font-semibold ${data.progression_allowed ? "text-green-700" : "text-red-600"}`}>{data.progression_allowed ? "May progress to the next professional year." : "Cannot progress until everything owed is cleared."}</p>
            {data.owed.length > 0 && <ul className="list-disc ml-5 mb-3 text-sm text-gray-800">{data.owed.map((o, i) => <li key={i}>{o.label}{o.course_number ? ` — ${o.course_number}` : ""} <span className="text-gray-500">({o.reason})</span></li>)}</ul>}
            {data.ncc_outstanding && data.ncc_outstanding.length > 0 && (
              <div className="mb-3 bg-amber-50 border border-amber-200 rounded-xl px-3 py-2 text-sm text-amber-900" data-testid="ug-ncc-outstanding">
                <p className="font-semibold">NCC outstanding (does not block progression; must be cleared before the internship):</p>
                <ul className="list-disc ml-5">{data.ncc_outstanding.map((n, i) => <li key={i}>{UG_YEAR_LABELS[n.professional_year] ?? `Year ${n.professional_year}`}{n.course_number ? ` — ${n.course_number}` : ""}</li>)}</ul>
              </div>
            )}
            {data.repeats && <RepeatsBlock studentId={studentId} r={data.repeats} canOverride={role === "super_admin"} onChanged={refresh} />}
            <table className="w-full text-sm border border-gray-200">
              <thead className="bg-gray-50"><tr>{["Course", "Academic year", "Gradesheet", "Status", "Percent", "Grade point", ""].map((h) => <th key={h} className="px-3 py-2 text-left font-semibold text-gray-700">{h}</th>)}</tr></thead>
              <tbody>{data.history.map((h, i) => (
                <tr key={i} className="border-t border-gray-100"><td className="px-3 py-2">{h.course_number}</td><td className="px-3 py-2">{h.academic_year ?? "—"}</td><td className="px-3 py-2">{TYPE[h.gradesheet_type] ?? h.gradesheet_type}</td>
                  <td className="px-3 py-2 font-semibold">{HIST_STATUS[h.status] ?? h.status}</td><td className="px-3 py-2">{h.percent ?? "—"}</td><td className="px-3 py-2">{h.grade_point ?? "—"}</td><td className="px-3 py-2 text-xs text-gray-500">{h.current ? "current" : "earlier attempt"}</td></tr>
              ))}</tbody>
            </table>
          </>
        )}
      </div>
    </div>
  );
}

interface ReportRow { student_id: string; name: string; roll: string | null; per_year: Record<string, number>; total: number; blocked: Record<string, string>; overrides: Override[] }
interface Report { enforced: boolean; year_limit: number; lifecycle_limit: number; students: ReportRow[] }

// Super Admin / Controller of Examination: read-only impact report of every UG student with a whole-year repeat (GET /ug/repeat-limits/report).
export function UgRepeatReportModal({ onClose }: { onClose: () => void }) {
  const { data, isLoading, isError, error } = useQuery<Report>({ queryKey: ["ug-repeat-report"], queryFn: async () => (await api.get("/ug/repeat-limits/report")).data });
  const th = "px-3 py-2 text-left font-semibold text-gray-700";
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4" role="dialog">
      <div className="bg-white rounded-2xl w-full max-w-5xl max-h-[90vh] overflow-auto p-6">
        <div className="flex justify-between items-start mb-3">
          <h2 className="text-xl font-bold text-gray-900">Whole-year repeat report</h2>
          <button onClick={onClose} aria-label="Close"><X size={20} /></button>
        </div>
        {isLoading ? <div className="py-8 text-center text-gray-600"><Loader2 className="animate-spin inline mr-2" />Loading…</div>
          : isError || !data ? <p className="text-red-600">{errText(error, "Could not load the report.")}</p> : (
          <>
            <p className="text-sm text-gray-700 mb-3">Limit per professional year: <b>{data.year_limit}</b> · lifecycle limit: <b>{data.lifecycle_limit}</b> · {data.enforced ? <b className="text-red-700">enforced</b> : <span>not enforced yet (report only)</span>}</p>
            {data.students.length === 0 ? <p className="text-gray-600 py-6 text-center">No UG student has a whole-year repeat.</p> : (
              <table className="w-full text-sm border border-gray-200">
                <thead className="bg-gray-50"><tr>{["Student", "Roll No", ...YEARS.map((y) => UG_YEAR_LABELS[y]), "Total", "Blocked", "Active overrides"].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
                <tbody>{data.students.map((s) => (
                  <tr key={s.student_id} className="border-t border-gray-100">
                    <td className="px-3 py-2">{s.name}</td><td className="px-3 py-2 font-mono">{s.roll ?? "—"}</td>
                    {YEARS.map((y) => <td key={y} className="px-3 py-2">{s.per_year?.[String(y)] ?? 0}</td>)}
                    <td className="px-3 py-2 font-semibold">{s.total}</td>
                    <td className="px-3 py-2 text-red-700 text-xs">{Object.entries(s.blocked ?? {}).map(([y, why]) => `${y === "lifecycle" ? "Lifecycle" : UG_YEAR_LABELS[Number(y)] ?? y}: ${why}`).join("; ") || "—"}</td>
                    <td className="px-3 py-2">{(s.overrides ?? []).filter((o) => !o.revoked_at).length}</td>
                  </tr>
                ))}</tbody>
              </table>
            )}
          </>
        )}
      </div>
    </div>
  );
}
