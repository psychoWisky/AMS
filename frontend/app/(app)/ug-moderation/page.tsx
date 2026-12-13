"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, Loader2, Plus, Scale, Search, Undo2, XCircle } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/services/api";
import { useRole } from "@/stores/auth.store";
import { UG_INCHARGE_ROLES, UG_YEAR_LABELS } from "@/lib/ug";
import { BatchInbox, BatchReviewPanel } from "@/components/ui/ug-batch-review";

// UG Moderation Committee - MANDATORY before a UG professional-year result is published. One committee per batch (academic year x UG programme x professional year):
// the Dean chairs it; the Incharge Academic Cell (UG) / Super Admin appoints Professor 1 (proposes) and Professor 2 (approves). Once the CoE has compiled the batch,
// Professor 1 proposes grace for ONE course and ONE component (Theory = converted /60 or Practical = converted /40, never both; up to the batch grace limit, 2 decimals),
// or moderation with zero grace (remark required). Professor 2 approves, then the Dean gives final approval; the CoE then recompiles and publishes. Original marks are never
// changed. Every permission shown here comes from the backend's can_* flags; each endpoint authorises independently.

interface Committee {
  id: string; calendar_id: string; academic_year: string | null; program_id: string; program: string; college_id: string; college: string | null; professional_year: number; professional_year_label: string;
  status: "open" | "moderated"; grace_limit: string; members: number; pending: null | "pending_review" | "pending_dean"; moderated_at: string | null;
}
interface Member { id: string; seat: 1 | 2; faculty_id: string; name: string | null; appointed_at: string | null; removed_at: string | null; removed_reason: string | null; active: boolean }
interface Proposal {
  id: string; number: number; status: "pending_review" | "pending_dean" | "approved" | "rejected" | "withdrawn" | "superseded"; no_grace: boolean; offering_id: string | null;
  course_number: string | null; component: "theory" | "practical" | null; marks: string; remark: string | null; proposed_by: string | null; proposed_at: string | null;
  reviewed_by: string | null; reviewed_at: string | null; review_remark: string | null; dean_by: string | null; dean_at: string | null; dean_remark: string | null;
  closed_at: string | null; supersedes_id: string | null;
}
interface Offering { offering_id: string; course_number: string; course_title: string; non_credit: boolean; ncc: boolean; grace_allowed: boolean; reason: string | null }
interface Detail {
  id: string; academic_year: string | null; program: string; professional_year_label: string; status: "open" | "moderated"; moderated_at: string | null; grace_limit: string;
  dean: string | null; complete: boolean; results_compiled: number; results_published: number; legacy_published?: number; grace_permitted?: boolean; members: Member[]; proposals: Proposal[]; approved: Proposal | null;
  offerings: Offering[]; my_seat: 1 | 2 | null; can_propose: boolean; can_review: boolean; can_dean: boolean; can_manage_members: boolean;
}
interface Faculty { id: string; name: string; email: string | null; designation: string | null; department: string | null }
interface Preview {
  course_number: string; component: string; marks: string; students: number; eligible: number; absent_or_excluded: number; capped: number; f_to_pass: number;
  rows: { student: string; roll: string | null; before: string; after: string; excluded: boolean; component_before?: string | null; component_after?: string | null; applied: string | null }[];
}
interface Programme { id: string; name: string }
interface Calendar { id: string; academic_year: string }

const errText = (e: unknown, fallback = "The request failed.") => {
  const d = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  if (typeof d === "string") return d;
  if (Array.isArray(d) && d[0]?.msg) return String(d[0].msg);
  return fallback;
};
const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "—");
const P_STATUS: Record<string, [string, string]> = {
  pending_review: ["Awaiting Professor 2", "bg-amber-100 text-amber-800"], pending_dean: ["Awaiting the Dean", "bg-blue-100 text-blue-800"],
  approved: ["Approved", "bg-green-100 text-green-700"], rejected: ["Rejected", "bg-red-100 text-red-700"], withdrawn: ["Withdrawn", "bg-gray-100 text-gray-600"],
  superseded: ["Superseded", "bg-gray-100 text-gray-600"],
};
const Badge = ({ s }: { s: string }) => <span className={`inline-flex px-2 py-0.5 rounded-full text-xs font-bold ${P_STATUS[s]?.[1] ?? "bg-gray-100 text-gray-700"}`}>{P_STATUS[s]?.[0] ?? s}</span>;
const COMPONENT: Record<string, string> = { theory: "Theory (converted /60)", practical: "Practical (converted /40)" };
const STATUS_TEXT: Record<string, string> = { pass: "Pass", F: "F", P: "P", AB: "AB", pending: "—" };
const describe = (p: Proposal) => (p.no_grace ? "Moderation with zero grace" : `+${p.marks} to ${p.course_number ?? "course"} — ${COMPONENT[p.component ?? ""] ?? p.component}`);
const MARKS_RE = /^\d+(\.\d{1,2})?$/;
const field = "border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]";
const btn = "inline-flex items-center gap-1.5 px-4 py-2 rounded-xl font-semibold disabled:opacity-50";

function CreateCommittee({ onCreated }: { onCreated: (id: string) => void }) {
  const [programId, setProgramId] = useState("");
  const [calendarId, setCalendarId] = useState("");
  const [year, setYear] = useState("");
  const [collegeId, setCollegeId] = useState("");
  const { data: colleges = [] } = useQuery<{ id: string; name: string }[]>({ queryKey: ["ug-moderation-colleges", programId], enabled: !!programId,
    queryFn: async () => (await api.get(`/ug/programmes/${programId}/colleges`)).data });
  const { data: programmes = [] } = useQuery<Programme[]>({ queryKey: ["ug-programmes"], queryFn: async () => (await api.get("/ug/programmes")).data });
  const { data: calendars = [] } = useQuery<Calendar[]>({ queryKey: ["ams-calendars"], queryFn: async () => (await api.get("/academic/calendars")).data });
  const create = useMutation({
    mutationFn: async () => (await api.post("/ug/moderation/committees", { calendar_id: calendarId, program_id: programId, professional_year: Number(year), college_id: collegeId })).data as { id: string },
    onSuccess: (r) => { toast.success("Moderation committee formed."); setYear(""); onCreated(r.id); },
    onError: (e) => toast.error(errText(e)),
  });
  return (
    <div className="bg-white rounded-2xl border border-gray-200 p-4 mb-4">
      <h2 className="font-bold text-gray-900 mb-2">Form a committee for a batch</h2>
      <div className="flex flex-wrap gap-3 items-center">
        <select value={calendarId} onChange={(e) => setCalendarId(e.target.value)} className={field} aria-label="Academic year">
          <option value="">Academic year…</option>
          {calendars.map((c) => <option key={c.id} value={c.id}>{c.academic_year}</option>)}
        </select>
        <select value={programId} onChange={(e) => { setProgramId(e.target.value); setCollegeId(""); }} className={field} aria-label="UG programme">
          <option value="">UG programme…</option>
          {programmes.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select>
        <select value={collegeId} onChange={(e) => setCollegeId(e.target.value)} className={field} aria-label="College">
          <option value="">College…</option>
          {colleges.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}
        </select>
        <select value={year} onChange={(e) => setYear(e.target.value)} className={field} aria-label="Professional year">
          <option value="">Professional year…</option>
          {[1, 2, 3, 4].map((y) => <option key={y} value={y}>{UG_YEAR_LABELS[y]}</option>)}
        </select>
        <button disabled={!programId || !calendarId || !collegeId || !year || create.isPending} onClick={() => create.mutate()} className={`${btn} bg-[#0D6E6E] text-white hover:bg-[#0a5858]`}>
          {create.isPending ? <Loader2 size={16} className="animate-spin" /> : <Plus size={16} />} Form committee
        </button>
      </div>
      <p className="text-xs text-gray-500 mt-2">Each college has its own committee, chaired by that college's Dean. Professors 1 and 2 are appointed by the Incharge Academic Cell (UG) or the Super Admin.</p>
    </div>
  );
}

function SeatEditor({ committeeId, seat, current, onDone }: { committeeId: string; seat: 1 | 2; current: Member | undefined; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const [search, setSearch] = useState("");
  const [pick, setPick] = useState("");
  const [reason, setReason] = useState("");
  const { data: faculty = [], isFetching } = useQuery<Faculty[]>({
    queryKey: ["ug-mod-faculty", search], enabled: open,
    queryFn: async () => (await api.get("/ug/moderation/eligible-faculty", { params: search ? { q: search } : {} })).data,
  });
  const save = useMutation({
    mutationFn: async () => (await api.put(`/ug/moderation/committees/${committeeId}/members`, { seat, faculty_id: pick, ...(current ? { reason: reason.trim() } : {}) })).data as { message: string; withdrawn_proposal?: string | null },
    onSuccess: (r) => { toast.success(r.withdrawn_proposal ? `${r.message} The pending proposal was withdrawn.` : r.message); setOpen(false); setPick(""); setReason(""); onDone(); },
    onError: (e) => toast.error(errText(e)),
  });
  if (!open) return <button onClick={() => setOpen(true)} className="text-sm font-semibold text-[#0D6E6E] hover:underline">{current ? "Replace" : "Appoint"}</button>;
  return (
    <div className="mt-2 border border-gray-200 rounded-xl p-3 bg-gray-50 space-y-2">
      <div className="flex gap-2">
        <input value={q} onChange={(e) => setQ(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") setSearch(q.trim()); }} placeholder="Search faculty by name or e-mail" className={`${field} flex-1`} aria-label="Search faculty" />
        <button onClick={() => setSearch(q.trim())} className={`${btn} border border-gray-300 bg-white`}><Search size={14} /> Search</button>
      </div>
      <select value={pick} onChange={(e) => setPick(e.target.value)} className={`${field} w-full`} aria-label={`Faculty for Professor ${seat}`}>
        <option value="">{isFetching ? "Loading…" : `Choose faculty (${faculty.length})…`}</option>
        {faculty.map((f) => <option key={f.id} value={f.id}>{f.name}{f.designation ? `, ${f.designation}` : ""}{f.department ? ` — ${f.department}` : ""}{f.email ? ` (${f.email})` : ""}</option>)}
      </select>
      {current && <input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Reason for replacing the current member (required)" className={`${field} w-full`} aria-label="Replacement reason" />}
      {current && <p className="text-xs text-amber-700">Replacing a member withdraws any proposal awaiting approval.</p>}
      <div className="flex gap-2">
        <button onClick={() => setOpen(false)} className={`${btn} border border-gray-300 bg-white`}>Cancel</button>
        <button disabled={!pick || (!!current && !reason.trim()) || save.isPending} onClick={() => save.mutate()} className={`${btn} bg-[#0D6E6E] text-white`}>{save.isPending && <Loader2 size={14} className="animate-spin" />}Save</button>
      </div>
    </div>
  );
}

function ProposalForm({ d, onDone }: { d: Detail; onDone: () => void }) {
  const [zero, setZero] = useState(false);
  const [offeringId, setOfferingId] = useState("");
  const [component, setComponent] = useState<"" | "theory" | "practical">("");
  const [marks, setMarks] = useState("");
  const [remark, setRemark] = useState("");
  const limit = Number(d.grace_limit);
  const marksOk = MARKS_RE.test(marks.trim()) && Number(marks) > 0 && Number(marks) <= limit;
  const ready = zero ? !!remark.trim() : !!offeringId && !!component && marksOk;
  const preview = useQuery<Preview>({
    queryKey: ["ug-mod-preview", d.id, offeringId, component, marks.trim()],
    enabled: !zero && !!offeringId && !!component && marksOk,
    queryFn: async () => (await api.get(`/ug/moderation/committees/${d.id}/preview`, { params: { offering_id: offeringId, component, marks: marks.trim() } })).data,
    placeholderData: (prev) => prev,
    retry: false,
  });
  const submit = useMutation({
    mutationFn: async () => (await api.post(`/ug/moderation/committees/${d.id}/proposals`, zero ? { no_grace: true, remark: remark.trim() } : { no_grace: false, offering_id: offeringId, component, marks: marks.trim(), remark: remark.trim() || null })).data,
    onSuccess: () => { toast.success("Proposal sent to Professor 2."); onDone(); },
    onError: (e) => toast.error(errText(e)),
  });
  const p = preview.data;
  return (
    <div className="border border-[#0D6E6E] rounded-2xl p-4 mb-4" data-testid="ug-mod-proposal-form">
      <h3 className="font-bold text-gray-900 mb-2">Propose moderation (Professor 1)</h3>
      <div className="flex gap-4 mb-3 text-sm">
        <label className="inline-flex items-center gap-1.5"><input type="radio" checked={!zero} onChange={() => setZero(false)} /> Grace for one course and one component</label>
        <label className="inline-flex items-center gap-1.5"><input type="radio" checked={zero} onChange={() => setZero(true)} /> Moderate with zero grace</label>
      </div>
      {!zero && (
        <div className="flex flex-wrap gap-3 items-start mb-3">
          <select value={offeringId} onChange={(e) => setOfferingId(e.target.value)} className={field} aria-label="Course">
            <option value="">Course…</option>
            {d.offerings.map((o) => <option key={o.offering_id} value={o.offering_id} disabled={!o.grace_allowed}>{o.course_number} — {o.course_title}{o.grace_allowed ? "" : ` (${o.reason ?? "not eligible"})`}</option>)}
          </select>
          <select value={component} onChange={(e) => setComponent(e.target.value as typeof component)} className={field} aria-label="Component">
            <option value="">Component…</option>
            <option value="theory">{COMPONENT.theory}</option>
            <option value="practical">{COMPONENT.practical}</option>
          </select>
          <div>
            <input value={marks} onChange={(e) => setMarks(e.target.value)} inputMode="decimal" placeholder={`Marks (max ${d.grace_limit})`} className={`${field} w-40`} aria-label="Grace marks" />
            {marks.trim() !== "" && !marksOk && <p className="text-xs text-red-600 mt-1">Greater than 0, at most {d.grace_limit}, up to 2 decimals.</p>}
          </div>
        </div>
      )}
      <textarea rows={2} value={remark} onChange={(e) => setRemark(e.target.value)} placeholder={zero ? "Remark (required for zero grace)" : "Remark (optional)"} className={`${field} w-full resize-none mb-3`} aria-label="Remark" />
      {!zero && offeringId && component && marksOk && (
        <div className="mb-3">
          <h4 className="font-semibold text-gray-800 mb-1">Preview {preview.isFetching && <Loader2 size={14} className="inline animate-spin ml-1" />}</h4>
          {preview.isError ? <p className="text-sm text-red-600">{errText(preview.error, "Could not preview.")}</p> : p && (
            <>
              <p className="text-sm text-gray-700 mb-2">{p.course_number} · {COMPONENT[p.component] ?? p.component} · +{p.marks}: {p.students} student(s), {p.eligible} eligible, {p.absent_or_excluded} absent / excluded, {p.capped} capped at the maximum, <b>{p.f_to_pass} F → Pass</b>.</p>
              <div className="overflow-auto max-h-72 border border-gray-200 rounded-xl">
                <table className="w-full text-sm">
                  <thead className="bg-gray-50 sticky top-0"><tr>{["Roll No", "Student", "Component before", "Grace applied", "Component after", "Before", "After"].map((h) => <th key={h} className="px-3 py-2 text-left font-semibold text-gray-700">{h}</th>)}</tr></thead>
                  <tbody>{p.rows.map((r, i) => (
                    <tr key={i} className={`border-t border-gray-100 ${r.before === "F" && r.after === "pass" ? "bg-green-50" : ""}`}>
                      <td className="px-3 py-1.5 font-mono">{r.roll ?? "—"}</td><td className="px-3 py-1.5">{r.student}</td>
                      {r.excluded ? <td className="px-3 py-1.5 text-gray-500 italic" colSpan={3}>Absent / excluded — no grace</td> : <>
                        <td className="px-3 py-1.5">{r.component_before ?? "—"}</td><td className="px-3 py-1.5">{r.applied ? `+${r.applied}` : "—"}</td><td className="px-3 py-1.5 font-semibold">{r.component_after ?? "—"}</td>
                      </>}
                      <td className="px-3 py-1.5">{STATUS_TEXT[r.before] ?? r.before}</td><td className="px-3 py-1.5 font-semibold">{STATUS_TEXT[r.after] ?? r.after}</td>
                    </tr>
                  ))}</tbody>
                </table>
              </div>
            </>
          )}
        </div>
      )}
      <button disabled={!ready || submit.isPending} onClick={() => submit.mutate()} className={`${btn} bg-[#0D6E6E] text-white hover:bg-[#0a5858]`}>{submit.isPending && <Loader2 size={14} className="animate-spin" />}Send to Professor 2</button>
    </div>
  );
}

function Decision({ p, kind, onDone }: { p: Proposal; kind: "review" | "dean"; onDone: () => void }) {
  const [remark, setRemark] = useState("");
  const act = useMutation({
    mutationFn: async (approve: boolean) => (await api.post(`/ug/moderation/proposals/${p.id}/${kind}`, { approve, remark: remark.trim() || null })).data,
    onSuccess: (_r, approve) => { toast.success(approve ? (kind === "dean" ? "Moderation approved. The CoE must recompile the batch before publishing." : "Approved and sent to the Dean.") : "Proposal rejected."); setRemark(""); onDone(); },
    onError: (e) => toast.error(errText(e)),
  });
  return (
    <div className="mt-3 space-y-2">
      <textarea rows={2} value={remark} onChange={(e) => setRemark(e.target.value)} placeholder="Remark (required to reject)" className={`${field} w-full resize-none`} aria-label="Decision remark" />
      <div className="flex gap-2">
        <button disabled={act.isPending} onClick={() => act.mutate(true)} className={`${btn} bg-green-600 text-white hover:bg-green-700`}><CheckCircle2 size={16} /> {kind === "dean" ? "Final approval (Dean)" : "Approve (Professor 2)"}</button>
        <button disabled={act.isPending || !remark.trim()} onClick={() => act.mutate(false)} className={`${btn} bg-red-600 text-white hover:bg-red-700`}><XCircle size={16} /> Reject</button>
      </div>
    </div>
  );
}

function CommitteeDetail({ id, batch, onChanged }: { id: string; batch: { calendarId: string; programId: string; professionalYear: number; collegeId: string }; onChanged: () => void }) {
  const qc = useQueryClient();
  const { data: d, isLoading, isError, error } = useQuery<Detail>({ queryKey: ["ug-mod-committee", id], queryFn: async () => (await api.get(`/ug/moderation/committees/${id}`)).data });
  const refresh = () => { qc.invalidateQueries({ queryKey: ["ug-mod-committee", id] }); onChanged(); };
  const withdraw = useMutation({
    mutationFn: async (pid: string) => (await api.post(`/ug/moderation/proposals/${pid}/withdraw`)).data,
    onSuccess: () => { toast.success("Proposal withdrawn."); refresh(); },
    onError: (e) => toast.error(errText(e)),
  });
  if (isLoading) return <div className="py-14 text-center text-gray-600"><Loader2 className="animate-spin inline mr-2" />Loading…</div>;
  if (isError || !d) return <div className="py-14 text-center text-red-600">{errText(error, "Could not load the committee.")}</div>;
  const active = (seat: 1 | 2) => d.members.find((m) => m.active && m.seat === seat);
  const inFlight = d.proposals.find((p) => p.status === "pending_review" || p.status === "pending_dean");
  return (
    <div data-testid="ug-mod-detail-wrap">
    <BatchReviewPanel batch={batch} />
    <div className="bg-white rounded-2xl border border-gray-200 p-5" data-testid="ug-mod-detail">
      <div className="flex flex-wrap justify-between gap-2 mb-3">
        <div>
          <h2 className="text-xl font-bold text-gray-900">{d.program} · {d.professional_year_label} · {d.academic_year ?? "—"}</h2>
          <p className="text-sm text-gray-700 mt-1">Chair: <b>{d.dean ?? "—"}</b> (Dean, UG) · Grace limit: <b>{d.grace_limit}</b> · Results compiled: {d.results_compiled} · published: {d.results_published}{d.my_seat ? <> · You are <b>Professor {d.my_seat}</b></> : null}</p>
        </div>
        <span className={`self-start px-3 py-1 rounded-full text-sm font-bold ${d.status === "moderated" ? "bg-green-100 text-green-700" : "bg-amber-100 text-amber-800"}`}>{d.status === "moderated" ? `Moderated ${when(d.moderated_at)}` : "Moderation pending"}</span>
      </div>
      {!!d.legacy_published && <p className="mb-3 text-sm bg-amber-50 border border-amber-200 text-amber-900 rounded-xl px-3 py-2" data-testid="ug-mod-legacy">{d.legacy_published} result(s) of this batch were published before moderation became mandatory. They can be republished after a supplementary without moderation; the remaining students need this committee&apos;s approval, <b>with zero grace only</b> (grace would change results that are already published).</p>}
      {!d.results_compiled && <p className="mb-3 text-sm bg-gray-50 border border-gray-200 rounded-xl px-3 py-2">The Controller of Examination has not compiled this batch yet; a proposal can be made once it is compiled.</p>}
      {d.approved && <p className="mb-3 text-sm bg-green-50 border border-green-200 text-green-800 rounded-xl px-3 py-2">Approved moderation: <b>{describe(d.approved)}</b>{d.approved.remark ? ` — ${d.approved.remark}` : ""}. The CoE must recompile the batch after this approval before publishing.</p>}

      <h3 className="font-bold text-gray-900 mb-2">Members</h3>
      <div className="grid md:grid-cols-2 gap-3 mb-4">
        {([1, 2] as const).map((seat) => {
          const m = active(seat);
          return (
            <div key={seat} className="border border-gray-200 rounded-xl p-3">
              <p className="text-sm text-gray-600">Professor {seat} <span className="text-xs">({seat === 1 ? "proposes" : "approves"})</span></p>
              <p className="font-semibold text-gray-900">{m?.name ?? <span className="text-amber-700">Not appointed</span>}</p>
              {m && <p className="text-xs text-gray-500">Appointed {when(m.appointed_at)}</p>}
              {d.can_manage_members && <SeatEditor committeeId={d.id} seat={seat} current={m} onDone={refresh} />}
            </div>
          );
        })}
      </div>
      {!d.complete && <p className="mb-3 text-sm text-amber-700">The committee is incomplete: both professors must be appointed before a proposal.</p>}

      {d.can_propose && <ProposalForm key={d.proposals.length} d={d} onDone={refresh} />}

      {inFlight && (
        <div className="border border-amber-300 bg-amber-50 rounded-2xl p-4 mb-4" data-testid="ug-mod-in-flight">
          <div className="flex flex-wrap items-center gap-2"><b>Proposal #{inFlight.number}</b> <Badge s={inFlight.status} /></div>
          <p className="text-sm text-gray-800 mt-1">{describe(inFlight)}{inFlight.remark ? ` — “${inFlight.remark}”` : ""}</p>
          <p className="text-xs text-gray-600">Proposed by {inFlight.proposed_by ?? "—"} on {when(inFlight.proposed_at)}{inFlight.reviewed_at ? ` · approved by ${inFlight.reviewed_by ?? "Professor 2"} on ${when(inFlight.reviewed_at)}` : ""}</p>
          {d.can_review && <Decision p={inFlight} kind="review" onDone={refresh} />}
          {d.can_dean && <Decision p={inFlight} kind="dean" onDone={refresh} />}
          {d.my_seat === 1 && (
            <button disabled={withdraw.isPending} onClick={() => withdraw.mutate(inFlight.id)} className={`${btn} mt-3 border border-gray-300 bg-white`}><Undo2 size={14} /> Withdraw</button>
          )}
        </div>
      )}

      <h3 className="font-bold text-gray-900 mb-2">Courses of the batch</h3>
      <div className="overflow-auto mb-4 border border-gray-200 rounded-xl">
        <table className="w-full text-sm">
          <thead className="bg-gray-50"><tr>{["Course", "Title", "Type", "Grace"].map((h) => <th key={h} className="px-3 py-2 text-left font-semibold text-gray-700">{h}</th>)}</tr></thead>
          <tbody>{d.offerings.map((o) => (
            <tr key={o.offering_id} className="border-t border-gray-100">
              <td className="px-3 py-2 font-mono">{o.course_number}</td><td className="px-3 py-2">{o.course_title}</td>
              <td className="px-3 py-2">{o.ncc ? "NCC (S / US)" : o.non_credit ? "Non-credit (S / US)" : "Credit"}</td>
              <td className="px-3 py-2">{o.grace_allowed ? <span className="text-green-700 font-semibold">Allowed</span> : <span className="text-gray-500">{o.reason ?? "Not allowed"}</span>}</td>
            </tr>
          ))}</tbody>
        </table>
      </div>

      <h3 className="font-bold text-gray-900 mb-2">Proposal history (audit trail)</h3>
      {d.proposals.length === 0 ? <p className="text-sm text-gray-600 mb-4">No proposals yet.</p> : (
        <div className="overflow-auto mb-4 border border-gray-200 rounded-xl">
          <table className="w-full text-sm">
            <thead className="bg-gray-50"><tr>{["#", "Status", "Moderation", "Remark", "Proposed", "Professor 2", "Dean", "Closed"].map((h) => <th key={h} className="px-3 py-2 text-left font-semibold text-gray-700">{h}</th>)}</tr></thead>
            <tbody>{d.proposals.map((p) => (
              <tr key={p.id} className="border-t border-gray-100 align-top">
                <td className="px-3 py-2">{p.number}</td><td className="px-3 py-2"><Badge s={p.status} /></td>
                <td className="px-3 py-2">{describe(p)}</td><td className="px-3 py-2">{p.remark ?? "—"}</td>
                <td className="px-3 py-2 text-xs">{p.proposed_by ?? "—"}<br />{when(p.proposed_at)}</td>
                <td className="px-3 py-2 text-xs">{p.reviewed_at ? <>{p.reviewed_by ?? "—"}<br />{when(p.reviewed_at)}{p.review_remark && <><br /><i>{p.review_remark}</i></>}</> : "—"}</td>
                <td className="px-3 py-2 text-xs">{p.dean_at ? <>{p.dean_by ?? "—"}<br />{when(p.dean_at)}{p.dean_remark && <><br /><i>{p.dean_remark}</i></>}</> : "—"}</td>
                <td className="px-3 py-2 text-xs">{when(p.closed_at)}{p.supersedes_id && <><br />supersedes an earlier approval</>}</td>
              </tr>
            ))}</tbody>
          </table>
        </div>
      )}

      <h3 className="font-bold text-gray-900 mb-2">Membership history</h3>
      <div className="overflow-auto border border-gray-200 rounded-xl">
        <table className="w-full text-sm">
          <thead className="bg-gray-50"><tr>{["Seat", "Faculty", "Appointed", "Removed", "Reason"].map((h) => <th key={h} className="px-3 py-2 text-left font-semibold text-gray-700">{h}</th>)}</tr></thead>
          <tbody>{d.members.length === 0 ? <tr><td colSpan={5} className="px-3 py-3 text-gray-600">No members appointed yet.</td></tr> : d.members.map((m) => (
            <tr key={m.id} className="border-t border-gray-100">
              <td className="px-3 py-2">Professor {m.seat}</td><td className="px-3 py-2">{m.name ?? "—"}{m.active && <span className="ml-2 text-xs text-green-700 font-semibold">current</span>}</td>
              <td className="px-3 py-2 text-xs">{when(m.appointed_at)}</td><td className="px-3 py-2 text-xs">{when(m.removed_at)}</td><td className="px-3 py-2">{m.removed_reason ?? "—"}</td>
            </tr>
          ))}</tbody>
        </table>
      </div>
    </div>
    </div>
  );
}

export default function UgModerationPage() {
  const qc = useQueryClient();
  const role = useRole();
  const [openId, setOpenId] = useState<string | null>(null);
  const canCreate = role === "super_admin" || (!!role && UG_INCHARGE_ROLES.includes(role));
  const { data: committees = [], isLoading, isError, error } = useQuery<Committee[]>({ queryKey: ["ug-mod-committees"], queryFn: async () => (await api.get("/ug/moderation/committees")).data });
  const refreshList = () => qc.invalidateQueries({ queryKey: ["ug-mod-committees"] });
  const th = "text-left px-4 py-3 font-semibold text-gray-700";
  return (
    <div className="p-6 w-full">
      <div className="mb-6">
        <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><Scale size={24} className="text-[#0D6E6E]" />UG Moderation</h1>
        <p className="text-gray-700 text-base mt-1">After the CoE compiles a batch, the Incharge Academic Cell (UG) decides whether it goes to moderation. Professor 1 proposes grace for one course and one component (or zero grace), Professor 2 approves and the Dean (UG) gives the final approval; the Controller of Examination then recompiles and publishes. Original marks are never changed.</p>
      </div>
      {(role === "super_admin" || (!!role && UG_INCHARGE_ROLES.includes(role))) && <BatchInbox />}
      {canCreate && <CreateCommittee onCreated={(id) => { refreshList(); setOpenId(id); }} />}
      <div className="bg-white rounded-2xl border border-gray-200 overflow-auto max-h-[45vh] mb-4">
        {isLoading ? <div className="flex items-center justify-center py-12 text-gray-600"><Loader2 className="animate-spin mr-2" />Loading…</div>
          : isError ? <div className="text-center py-12 text-red-600">{errText(error, "Could not load the committees.")}</div>
          : committees.length === 0 ? <div className="text-center py-12 text-gray-600">{role === "faculty" || role === "hod" ? "You are not a member of any UG moderation committee." : "No moderation committees yet."}</div>
          : (
            <table className="w-full text-sm">
              <thead className="bg-gray-50 border-b border-gray-200 sticky top-0 z-10"><tr>{["Academic year", "Programme", "College", "Professional year", "Members", "Pending", "Status", ""].map((h) => <th key={h} className={th}>{h}</th>)}</tr></thead>
              <tbody>{committees.map((c, i) => (
                <tr key={c.id} className={openId === c.id ? "bg-[#E6F4F4]" : i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                  <td className="px-4 py-3">{c.academic_year ?? "—"}</td><td className="px-4 py-3">{c.program}</td><td className="px-4 py-3">{c.college ?? "—"}</td><td className="px-4 py-3">{c.professional_year_label}</td>
                  <td className="px-4 py-3">{c.members} / 2</td>
                  <td className="px-4 py-3">{c.pending ? <Badge s={c.pending} /> : "—"}</td>
                  <td className="px-4 py-3">{c.status === "moderated" ? <span className="text-green-700 font-semibold">Moderated {when(c.moderated_at)}</span> : <span className="text-amber-700 font-semibold">Open</span>}</td>
                  <td className="px-4 py-3"><button onClick={() => setOpenId(c.id)} className="px-3 py-1.5 text-sm font-semibold text-[#0D6E6E] border border-[#0D6E6E] rounded-lg hover:bg-[#E6F4F4]">Open</button></td>
                </tr>
              ))}</tbody>
            </table>
          )}
      </div>
      {openId && (() => { const c = committees.find((x) => x.id === openId);
        return c ? <CommitteeDetail key={openId} id={openId} batch={{ calendarId: c.calendar_id, programId: c.program_id, professionalYear: c.professional_year, collegeId: c.college_id }} onChanged={refreshList} /> : null; })()}
    </div>
  );
}
