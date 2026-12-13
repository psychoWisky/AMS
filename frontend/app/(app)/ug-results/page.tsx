"use client";
import { useState } from "react";
import Link from "next/link";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { ClipboardCheck, Eye, Loader2, Scale, X } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/services/api";
import { UgRepeatReportModal } from "@/components/ui/ug-progress";
import { BatchReviewPanel } from "@/components/ui/ug-batch-review";

// UG Results (Controller of Examination): compile each student's professional-year result from the LATEST approved UG gradesheet of each course (new, revised or make-up),
// then publish. Numerical marks and grade points only (never an alphabetical grade). Outcomes: Pass (every course passed, with the year GPA), Withheld (a P / F / AB is still
// to be cleared: a P course is repeated with the next batch, an F within the limit gets a supplementary examination, an AB a make-up) or Repeat the professional year
// (F limit exceeded - 3 in the 1st year, 2 later - or a supplementary examination failed).

interface Group { calendar_id: string; academic_year: string; program_id: string; program: string; professional_year: number; professional_year_label: string; offerings: number }
interface StudentRow { student_id: string; name: string; roll_no: string | null; courses_total: number; courses_finalized: number; pending_courses: string[] | number; ready: boolean; failed_courses: number | string[] | null; p_courses: number | null; ab_courses: number | null; preview_outcome: string | null; result: { id: string; status: string; outcome: string; version: number; gpa: string | null } | null }
interface CourseLine { course_number: string; course_title: string; status: string; internal_20: string | null; practical_40: string | null; theory_papers_40: string | null; theory_60: string | null; total_100: string | null; percent: string | null; grade_point: string | null; credits: number | null; practical_pass: boolean | null; theory_pass: boolean | null; course_pass: boolean | null; attempt_no: number; attempt_kind: string; academic_year: string | null; non_credit?: boolean; ncc?: boolean; grace_theory?: string | null; grace_practical?: string | null }
interface Detail { id: string; student_name: string; student_roll: string | null; program: string | null; academic_year: string | null; professional_year_label: string; status: string; version: number; outcome: string; gpa: string | null; cgpa: string | null; compiled_at: string | null; published_at: string | null; courses: CourseLine[]; owed: { kind?: string; label: string; course_number: string | null }[]; versions: { version: number; outcome: string; status: string; gpa: string | null; courses: { course_number: string; status: string }[] }[] }

const errText = (e: unknown) => (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "The request failed.";
const count = (v: number | string[] | null) => (v == null ? 0 : Array.isArray(v) ? v.length : v);
const key = (g: Group) => `${g.calendar_id}|${g.program_id}|${g.professional_year}`;
const PF = ({ ok }: { ok: boolean | null }) => ok == null ? <span className="text-gray-400">—</span> : <span className={ok ? "text-green-700 font-semibold" : "text-red-600 font-semibold"}>{ok ? "Pass" : "Fail"}</span>;
const OUTCOME_LABEL: Record<string, string> = { pass: "Pass", withheld: "Withheld", repeat_year: "Repeat the professional year" };
const outcomeLabel = (o: string) => OUTCOME_LABEL[o] ?? o;
const outcomeColour = (o: string) => (o === "pass" ? "text-green-700" : "text-red-600");
const STATUS_TEXT: Record<string, string> = { pass: "Pass", F: "F", P: "P (attendance)", AB: "AB (absent, authorised)", S: "Satisfactory (S)", US: "Unsatisfactory (US)" };
const PASSED = new Set(["pass", "S"]);
// Moderation grace (Dean-approved) is shown next to the converted component it was added to; the original marks are never changed.
const Grace = ({ v }: { v?: string | null }) => (v && Number(v) > 0 ? <span className="block text-xs font-semibold text-indigo-700" title="Grace added by the approved moderation">+{v} (moderation)</span> : null);

function DetailModal({ id, onClose }: { id: string; onClose: () => void }) {
  const { data: d, isLoading } = useQuery<Detail>({ queryKey: ["ug-result", id], queryFn: async () => (await api.get(`/ug/results/${id}`)).data });
  const th = "px-3 py-2 text-left font-semibold text-gray-700";
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4" role="dialog">
      <div className="bg-white rounded-2xl w-full max-w-5xl max-h-[90vh] overflow-auto p-6">
        <div className="flex justify-between items-start mb-4">
          <h2 className="text-xl font-bold text-gray-900">UG professional-year result</h2>
          <button onClick={onClose} aria-label="Close"><X size={20} /></button>
        </div>
        {isLoading || !d ? <div className="py-10 text-center text-gray-600"><Loader2 className="animate-spin inline mr-2" />Loading…</div> : (
          <>
            <p className="text-gray-800">{d.student_name} · {d.student_roll ?? "—"} · {d.program ?? "—"} · {d.professional_year_label} · {d.academic_year ?? "—"}</p>
            <p className="mt-1 mb-4 text-sm text-gray-700">Status: <b>{d.status}</b> (v{d.version}) · Overall: <b className={outcomeColour(d.outcome)}>{outcomeLabel(d.outcome)}</b>{d.gpa && <> · GPA <b>{d.gpa}</b></>}{d.cgpa && <> · CGPA <b>{d.cgpa}</b></>}</p>
            {d.owed.length > 0 && <ul className="mb-3 text-sm text-amber-800 list-disc ml-5">{d.owed.map((o, i) => <li key={i}>{o.label}{o.course_number ? ` — ${o.course_number}` : ""}{o.kind === "ncc_outstanding" && <span className="ml-1 text-xs text-gray-600">(NCC — does not block progression; must be cleared before the internship)</span>}</li>)}</ul>}
            <table className="w-full text-sm border border-gray-200">
              <thead className="bg-gray-50"><tr>
                {["Course", "Internal /20", "Practical /40", "Theory papers /40", "Theory /60", "Total /100", "Percent", "Grade point", "Credits", "Theory ≥30", "Practical pass", "Outcome"].map((h) => <th key={h} className={th}>{h}</th>)}
              </tr></thead>
              <tbody>
                {d.courses.map((c) => {
                  const head = <td className="px-3 py-2">{c.course_number}{c.ncc && <span className="ml-1 px-1.5 py-0.5 bg-amber-50 text-amber-800 rounded text-[10px] font-bold">NCC</span>}<span className="block text-xs text-gray-500">{c.course_title} · {c.academic_year ?? "—"}{c.attempt_no > 1 ? ` · attempt ${c.attempt_no}` : ""}{c.attempt_kind !== "new" ? ` · ${c.attempt_kind === "revised" ? "supplementary" : "make-up"}` : ""}</span></td>;
                  const outcome = <td className={`px-3 py-2 font-semibold ${PASSED.has(c.status) ? "text-green-700" : "text-red-600"}`}>{STATUS_TEXT[c.status] ?? c.status}</td>;
                  if (c.non_credit) return (   // a UG non-credit course: S / US only - no marks, grade point or credits; never in the GPA
                    <tr key={c.course_number} className="border-t border-gray-100">{head}<td className="px-3 py-2 text-gray-500 italic" colSpan={10}>Non-credit course — Satisfactory / Unsatisfactory only (not counted in the GPA)</td>{outcome}</tr>
                  );
                  return (
                    <tr key={c.course_number} className="border-t border-gray-100">
                      {head}
                      <td className="px-3 py-2">{c.internal_20 ?? "—"}</td><td className="px-3 py-2">{c.practical_40 ?? "—"}<Grace v={c.grace_practical} /></td><td className="px-3 py-2">{c.theory_papers_40 ?? "—"}</td>
                      <td className="px-3 py-2">{c.theory_60 ?? "—"}<Grace v={c.grace_theory} /></td><td className="px-3 py-2 font-semibold">{c.total_100 ?? "—"}</td>
                      <td className="px-3 py-2">{c.percent ?? "—"}</td><td className="px-3 py-2 font-semibold">{c.grade_point ?? "—"}</td><td className="px-3 py-2">{c.credits ?? "—"}</td>
                      <td className="px-3 py-2"><PF ok={c.theory_pass} /></td><td className="px-3 py-2"><PF ok={c.practical_pass} /></td>{outcome}
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {d.versions.length > 0 && <p className="mt-3 text-sm text-gray-700">Earlier versions kept: {d.versions.map((v) => `v${v.version} (${outcomeLabel(v.outcome)}, ${v.status})`).join(" · ")}</p>}
          </>
        )}
      </div>
    </div>
  );
}

export default function UgResultsPage() {
  const qc = useQueryClient();
  const [sel, setSel] = useState("");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [openId, setOpenId] = useState<string | null>(null);
  const [publishErrors, setPublishErrors] = useState<{ name: string; detail: string }[]>([]);
  const [showRepeats, setShowRepeats] = useState(false);

  const { data: groups = [] } = useQuery<Group[]>({ queryKey: ["ug-coe-groups"], queryFn: async () => (await api.get("/ug/results/coe/groups")).data });
  const g = groups.find((x) => key(x) === sel);
  const { data: students = [], isLoading } = useQuery<StudentRow[]>({
    queryKey: ["ug-coe-students", sel],
    enabled: !!g,
    queryFn: async () => (await api.get("/ug/results/coe/students", { params: { calendar_id: g!.calendar_id, program_id: g!.program_id, professional_year: g!.professional_year } })).data,
  });

  const refresh = () => qc.invalidateQueries({ queryKey: ["ug-coe-students"] });
  const compile = useMutation({
    mutationFn: async () => (await api.post("/ug/results/coe/compile", { calendar_id: g!.calendar_id, program_id: g!.program_id, professional_year: g!.professional_year, student_ids: [...picked] })).data as { compiled: { student_id: string }[]; errors: { student_id: string; detail: string }[] },
    onSuccess: (r) => {
      const e: Record<string, string> = {}; r.errors.forEach((x) => { e[x.student_id] = x.detail; }); setErrors(e);
      if (r.compiled.length) toast.success(`${r.compiled.length} result(s) compiled.`);
      if (r.errors.length) toast.error(`${r.errors.length} student(s) could not be compiled.`);
      setPicked(new Set()); refresh();
    },
    onError: (e) => toast.error(errText(e)),
  });
  const publish = useMutation({
    mutationFn: async () => (await api.post("/ug/results/coe/publish", { result_ids: students.filter((s) => picked.has(s.student_id) && s.result).map((s) => s.result!.id) })).data as { published: string[] | number; errors: { result_id: string; detail: string }[] },
    onSuccess: (r) => {
      const n = Array.isArray(r.published) ? r.published.length : r.published;
      if (n) toast.success(`${n} result(s) published.`);
      // Map each refusal (e.g. "Moderation is pending: ..." / "Recompile this result after the moderation approval before publishing it.") back to its student row.
      const byResult = new Map(students.filter((s) => s.result).map((s) => [s.result!.id, s]));
      const e: Record<string, string> = {};
      const list = r.errors.map((x) => { const s = byResult.get(x.result_id); if (s) e[s.student_id] = x.detail; return { name: s ? `${s.name}${s.roll_no ? ` (${s.roll_no})` : ""}` : "Result", detail: x.detail }; });
      setErrors(e); setPublishErrors(list);
      if (r.errors.length) toast.error(`${r.errors.length} result(s) could not be published: ${[...new Set(r.errors.map((x) => x.detail))].join(" · ")}`);
      setPicked(new Set()); refresh();
    },
    onError: (e) => toast.error(errText(e)),
  });

  const toggle = (id: string) => setPicked((p) => { const n = new Set(p); if (n.has(id)) n.delete(id); else n.add(id); return n; });
  const th = "text-left px-4 py-3 font-semibold text-gray-700";
  const done = (s: StudentRow) => s.result?.status === "published" && s.result.outcome === "pass";   // nothing left to compile or publish
  const todo = students.filter((s) => !done(s));
  const canPublish = students.some((s) => picked.has(s.student_id) && s.result);

  return (
    <div className="p-6 w-full">
      <div className="mb-6">
        <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><ClipboardCheck size={24} className="text-[#0D6E6E]" />UG Result Compilation</h1>
        <p className="text-gray-700 text-base mt-1">Compile and publish professional-year results from the latest approved gradesheet of each course. Theory ≥ 30/60 and the practical pass mark are each mandatory. The year GPA is calculated once every course is passed; anything still owed (P, F, AB) withholds it.</p>
      </div>
      <div className="mb-4 bg-indigo-50 border border-indigo-200 text-indigo-900 rounded-xl px-4 py-3 text-sm flex flex-wrap items-center gap-2" data-testid="ug-moderation-note">
        <Scale size={16} className="shrink-0" />
        <span><b>Compile, forward, then publish.</b> Compile the batch and forward it to the Incharge Academic Cell (UG). The Incharge either returns it to you (publish) or sends it to the Moderation Committee (Professor 1 → Professor 2 → Dean); after the Dean&apos;s approval, recompile and publish.</span>
        <Link href="/ug-moderation" className="font-semibold underline">Open UG Moderation</Link>
        <button type="button" onClick={() => setShowRepeats(true)} className="ml-auto px-3 py-1.5 border border-indigo-300 rounded-lg font-semibold hover:bg-indigo-100">Whole-year repeat report</button>
      </div>
      <div className="flex flex-wrap gap-3 mb-4 items-center">
        <select value={sel} onChange={(e) => { setSel(e.target.value); setPicked(new Set()); setErrors({}); setPublishErrors([]); }} className="border border-gray-200 rounded-xl px-3 py-2.5 text-base" aria-label="Professional year group">
          <option value="">Select programme and professional year…</option>
          {groups.map((x) => <option key={key(x)} value={key(x)}>{x.program} · {x.professional_year_label} · {x.academic_year} ({x.offerings} offering{x.offerings === 1 ? "" : "s"})</option>)}
        </select>
        <button disabled={!picked.size || compile.isPending} onClick={() => compile.mutate()} className="px-4 py-2.5 bg-[#0D6E6E] text-white font-semibold rounded-xl disabled:opacity-50">Compile selected</button>
        <button disabled={!canPublish || publish.isPending} onClick={() => publish.mutate()} className="px-4 py-2.5 border border-[#0D6E6E] text-[#0D6E6E] font-semibold rounded-xl disabled:opacity-50">Publish selected</button>
      </div>
      {publishErrors.length > 0 && (
        <div className="mb-4 bg-red-50 border border-red-200 text-red-800 rounded-xl px-4 py-3 text-sm" role="alert" data-testid="ug-publish-errors">
          <div className="flex justify-between items-start gap-2">
            <p className="font-semibold">{publishErrors.length} result(s) were not published:</p>
            <button onClick={() => setPublishErrors([])} aria-label="Dismiss"><X size={16} /></button>
          </div>
          <ul className="list-disc ml-5 mt-1">{publishErrors.map((x, i) => <li key={i}><b>{x.name}</b>: {x.detail}</li>)}</ul>
          {publishErrors.some((x) => /moderation/i.test(x.detail)) && <p className="mt-1">See <Link href="/ug-moderation" className="font-semibold underline">UG Moderation</Link> for the committee of this batch.</p>}
        </div>
      )}
      <div className="bg-white rounded-2xl border border-gray-200 overflow-auto max-h-[65vh]">
        {!g ? <div className="text-center py-14 text-gray-600">Choose a programme and professional year.</div>
          : isLoading ? <div className="flex items-center justify-center py-16 text-gray-600"><Loader2 className="animate-spin mr-2" />Loading…</div>
          : students.length === 0 ? <div className="text-center py-14 text-gray-600">No students found.</div>
          : (
            <table className="w-full text-sm">
              <thead className="bg-gray-50 border-b border-gray-200 sticky top-0 z-10"><tr>
                <th className={th}><input type="checkbox" aria-label="Select all" checked={todo.length > 0 && picked.size === todo.length} disabled={todo.length === 0} onChange={() => setPicked(picked.size === todo.length ? new Set() : new Set(todo.map((s) => s.student_id)))} /></th>
                {["Student", "Roll No", "Courses finalised", "Ready", "F / P / AB", "Result", "GPA", "Status", ""].map((h) => <th key={h} className={th}>{h}</th>)}
              </tr></thead>
              <tbody>
                {students.map((s, i) => (
                  <tr key={s.student_id} className={errors[s.student_id] ? "bg-red-50" : i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                    <td className="px-4 py-3"><input type="checkbox" checked={picked.has(s.student_id)} disabled={done(s)} title={done(s) ? "Already published" : undefined} onChange={() => toggle(s.student_id)} aria-label={`Select ${s.name}`} /></td>
                    <td className="px-4 py-3">{s.name}{errors[s.student_id] && <span className="block text-xs text-red-600">{errors[s.student_id]}</span>}</td>
                    <td className="px-4 py-3">{s.roll_no ?? "—"}</td>
                    <td className="px-4 py-3">{s.courses_finalized} / {s.courses_total}{count(s.pending_courses) > 0 && <span className="block text-xs text-amber-700">{count(s.pending_courses)} pending</span>}</td>
                    <td className="px-4 py-3">{s.ready ? "Yes" : "No"}</td>
                    <td className="px-4 py-3">{s.ready ? `${count(s.failed_courses)} / ${s.p_courses ?? 0} / ${s.ab_courses ?? 0}` : "—"}{s.ready && s.preview_outcome && !s.result && <span className="block text-xs text-gray-600">would be: {outcomeLabel(s.preview_outcome)}</span>}</td>
                    <td className="px-4 py-3">{s.result ? <b className={outcomeColour(s.result.outcome)}>{outcomeLabel(s.result.outcome)}</b> : "—"}</td>
                    <td className="px-4 py-3">{s.result?.gpa ?? "—"}</td>
                    <td className="px-4 py-3">{s.result ? `${s.result.status} (v${s.result.version})` : "Not compiled"}</td>
                    <td className="px-4 py-3">{s.result && <button onClick={() => setOpenId(s.result!.id)} className="flex items-center gap-1.5 px-3 py-1.5 text-sm font-semibold text-[#0D6E6E] border border-[#0D6E6E] rounded-lg hover:bg-[#E6F4F4]"><Eye size={13} /> View</button>}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
      </div>
      {g && <div className="mt-4"><BatchReviewPanel batch={{ calendarId: g.calendar_id, programId: g.program_id, professionalYear: g.professional_year }} actions /></div>}
      {openId && <DetailModal id={openId} onClose={() => setOpenId(null)} />}
      {showRepeats && <UgRepeatReportModal onClose={() => setShowRepeats(false)} />}
    </div>
  );
}
