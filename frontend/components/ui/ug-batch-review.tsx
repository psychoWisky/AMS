"use client";
// UG batch review: where a compiled professional-year batch stands between the CoE, the Incharge Academic Cell (UG) and the Moderation Committee - who holds it now, what is
// expected of them, the history (when / who / remark), and the actions the signed-in person may take (the backend's `can` flags decide; each endpoint authorises on its own).
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2 } from "lucide-react";
import { toast } from "sonner";
import { api } from "@/services/api";

export type BatchRef = { calendarId: string; programId: string; professionalYear: number; collegeId?: string } | { sheetId: string };

interface Batch {
  calendar_id: string; program_id: string; college_id: string; college: string | null; professional_year: number; professional_year_label: string; academic_year: string | null; program: string;
  state: string | null; holder_code: string; holder: string; expected: string; compiled: number; published: number;
  can: { forward: boolean; decide: boolean; request_recall: boolean; decide_recall: boolean };
  history: { at: string | null; action: string; by: string | null; role: string | null; remark: string | null }[];
}

const errText = (e: unknown) => (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "The request failed.";
const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "—");
const HOLDER_COLOUR: Record<string, string> = { published: "bg-green-100 text-green-700", coe: "bg-sky-100 text-sky-800", incharge: "bg-indigo-100 text-indigo-800", dean: "bg-purple-100 text-purple-800" };

// A batch is ONE college's students of a programme and professional year, so a gradesheet (whose students may sit in several colleges) shows one panel per college.
export function BatchReviewPanel({ batch, actions = false }: { batch: BatchRef; actions?: boolean }) {
  const keyPart = "sheetId" in batch ? batch.sheetId : `${batch.calendarId}|${batch.programId}|${batch.professionalYear}|${batch.collegeId ?? "all"}`;
  const { data, isLoading, isError } = useQuery<Batch[]>({
    queryKey: ["ug-batch-review", keyPart],
    retry: false,
    queryFn: async () => {
      // a gradesheet or a whole programme-year -> every college's batch; one college -> that batch
      const url = "sheetId" in batch ? `/ug/batch-review/by-sheet/${batch.sheetId}` : batch.collegeId ? "/ug/batch-review" : "/ug/batch-review/by-batch";
      const r = (await api.get(url, "sheetId" in batch ? undefined : { params: { calendar_id: batch.calendarId, program_id: batch.programId, professional_year: batch.professionalYear, college_id: batch.collegeId } })).data;
      return Array.isArray(r) ? r : [r];
    },
  });
  if (isLoading) return <div className="py-4 text-center text-gray-600"><Loader2 className="animate-spin inline mr-2" />Loading…</div>;
  if (isError || !data) return null;     // out of scope or not a UG batch: nothing to show
  return <>{data.map((d) => <BatchCard key={d.college_id} d={d} actions={actions} />)}</>;
}

function BatchCard({ d, actions }: { d: Batch; actions: boolean }) {
  const qc = useQueryClient();
  const [remark, setRemark] = useState("");
  const act = useMutation({
    mutationFn: async (a: { path: string; body?: Record<string, unknown> }) =>
      (await api.post(`/ug/batch-review/${a.path}`, { calendar_id: d.calendar_id, program_id: d.program_id, college_id: d.college_id, professional_year: d.professional_year, remark: remark.trim() || null, ...a.body })).data,
    onSuccess: () => { toast.success("Done."); setRemark(""); qc.invalidateQueries({ queryKey: ["ug-batch-review"] }); qc.invalidateQueries({ queryKey: ["ug-batch-list"] }); qc.invalidateQueries({ queryKey: ["ug-coe-students"] }); },
    onError: (e) => toast.error(errText(e)),
  });
  const btn = "px-4 py-2 rounded-xl text-sm font-semibold disabled:opacity-50";
  const can = d.can;
  const any = can.forward || can.decide || can.request_recall || can.decide_recall;
  return (
    <div className="bg-white rounded-2xl border border-gray-200 p-5 mb-5" data-testid="ug-batch-review">
      <div className="flex flex-wrap items-start justify-between gap-2 mb-2">
        <h2 className="text-base font-bold text-gray-900">Result stage — {d.program} · {d.professional_year_label} · {d.college ?? "—"} · {d.academic_year ?? "—"}</h2>
        <span className={`px-3 py-1 rounded-full text-sm font-bold ${HOLDER_COLOUR[d.holder_code] ?? "bg-amber-100 text-amber-800"}`}>With: {d.holder}</span>
      </div>
      <p className="text-sm text-gray-700 mb-3">{d.expected} <span className="text-gray-500">({d.compiled} result(s) compiled, {d.published} published)</span></p>
      {actions && any && (
        <div className="mb-4 border border-gray-200 rounded-xl p-3 space-y-2 bg-gray-50">
          <input value={remark} onChange={(e) => setRemark(e.target.value)} placeholder={can.request_recall || can.decide_recall ? "Remark (required to request or reject)" : "Remark (optional)"} aria-label="Remark"
            className="w-full border border-gray-300 rounded-xl px-3 py-2 text-sm bg-white focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
          <div className="flex flex-wrap gap-2">
            {can.forward && <button disabled={act.isPending} onClick={() => act.mutate({ path: "forward" })} className={`${btn} bg-[#0D6E6E] text-white`}>Forward to Incharge Academic Cell (UG)</button>}
            {can.decide && <>
              <button disabled={act.isPending} onClick={() => act.mutate({ path: "decide", body: { decision: "moderation" } })} className={`${btn} bg-indigo-700 text-white`}>Send to Moderation Committee</button>
              <button disabled={act.isPending} onClick={() => act.mutate({ path: "decide", body: { decision: "return" } })} className={`${btn} border border-[#0D6E6E] text-[#0D6E6E]`}>Return to CoE (no moderation)</button>
            </>}
            {can.request_recall && <button disabled={act.isPending || !remark.trim()} onClick={() => act.mutate({ path: "recall-request" })} className={`${btn} border border-indigo-600 text-indigo-700`}>Ask the CoE to send it back</button>}
            {can.decide_recall && <>
              <button disabled={act.isPending} onClick={() => act.mutate({ path: "recall-decision", body: { accept: true } })} className={`${btn} bg-[#0D6E6E] text-white`}>Accept — return to Incharge</button>
              <button disabled={act.isPending || !remark.trim()} onClick={() => act.mutate({ path: "recall-decision", body: { accept: false } })} className={`${btn} border border-red-500 text-red-600`}>Reject</button>
            </>}
          </div>
        </div>
      )}
      <h3 className="text-sm font-bold text-gray-800 mb-2">History</h3>
      {d.history.length === 0 ? <p className="text-sm text-gray-600">No activity yet.</p> : (
        <ol className="space-y-2 border-l-2 border-gray-200 ml-1">
          {d.history.map((h, i) => (
            <li key={i} className="pl-3 relative">
              <span className="absolute -left-[5px] top-1.5 w-2 h-2 rounded-full bg-[#0D6E6E]" />
              <p className="text-sm text-gray-900 font-semibold">{h.action}</p>
              <p className="text-xs text-gray-600">{when(h.at)} · {h.by ?? "—"}{h.role ? ` (${h.role})` : ""}</p>
              {h.remark && <p className="text-xs text-gray-700 italic">“{h.remark}”</p>}
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

interface ListedBatch { calendar_id: string; program_id: string; college_id: string; college: string | null; professional_year: number; professional_year_label: string; academic_year: string | null; program: string; holder: string; holder_code: string }

/** The Incharge Academic Cell's (and Super Admin's) view: every compiled batch in scope, each with its panel and the decision buttons. */
export function BatchInbox() {
  const { data = [], isLoading } = useQuery<ListedBatch[]>({ queryKey: ["ug-batch-list"], queryFn: async () => (await api.get("/ug/batch-review/list")).data });
  if (isLoading) return null;
  if (data.length === 0) return <p className="text-sm text-gray-600 mb-4">No compiled UG batch yet.</p>;
  return (
    <section className="mb-5" data-testid="ug-batch-inbox">
      <h2 className="text-lg font-bold text-gray-900 mb-2">Compiled batches — decision on moderation</h2>
      {data.map((b) => (
        <details key={`${b.calendar_id}|${b.program_id}|${b.professional_year}|${b.college_id}`} className="mb-2" open={b.holder_code === "incharge"}>
          <summary className="cursor-pointer text-sm font-semibold text-gray-900 py-2">{b.program} · {b.professional_year_label} · {b.college ?? "—"} · {b.academic_year ?? "—"} — with {b.holder}</summary>
          <BatchReviewPanel batch={{ calendarId: b.calendar_id, programId: b.program_id, professionalYear: b.professional_year, collegeId: b.college_id }} actions />
        </details>
      ))}
    </section>
  );
}
