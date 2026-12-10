"use client";
// Request Tracker (BUSINESS_LOGIC.md AR) — every approval request the user is part of, across all AMS workflows,
// with a continuous timeline. Read-only: approving/reverting still happens on each workflow's own page.
import { useState } from "react";
import Link from "next/link";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, CircleDot, Clock, ExternalLink, Loader2, RotateCcw, Search, Send, X, XCircle } from "lucide-react";
import { api } from "@/services/api";
import { useRole } from "@/stores/auth.store";

const REQUEST_TABS = [
  { key: "new", label: "New" }, { key: "pending", label: "Pending" }, { key: "approved", label: "Approved" },
  { key: "revised", label: "Returned for correction" }, { key: "rejected", label: "Rejected" }, { key: "history", label: "History" },
] as const;
type TabKey = (typeof REQUEST_TABS)[number]["key"];

interface RequestRow {
  module: string; module_label: string; id: string; title: string; student_name: string | null; student_roll: string | null;
  initiated_by: string | null; state: string; state_label: string; resubmitted: boolean; current_stage: string | null;
  current_holders: string[]; waiting_for_me: boolean; steps_done: number; steps_total: number; steps_left: number;
  updated_at: string | null; href: string; tabs: string[];
}
interface TimelineEntry { at: string | null; action: string; stage: string; by: string | null; remark: string | null }
interface Summary { counts: Record<TabKey, number>; modules: { key: string; label: string }[] }

const STATE_STYLE: Record<string, string> = {
  in_progress: "bg-amber-100 text-amber-800", revised: "bg-orange-100 text-orange-800", approved: "bg-green-100 text-green-700",
  rejected: "bg-red-100 text-red-700", cancelled: "bg-gray-100 text-gray-600",
};
const ACTION: Record<string, { label: string; icon: typeof CheckCircle2; color: string }> = {
  submitted: { label: "Submitted", icon: Send, color: "text-sky-700" },
  resubmitted: { label: "Resubmitted", icon: Send, color: "text-sky-700" },
  approved: { label: "Approved", icon: CheckCircle2, color: "text-green-700" },
  "deemed approved": { label: "Deemed approved (deadline passed)", icon: CheckCircle2, color: "text-green-700" },
  accepted: { label: "Accepted", icon: CheckCircle2, color: "text-green-700" },
  evaluated: { label: "Evaluation submitted", icon: CheckCircle2, color: "text-green-700" },
  completed: { label: "Fully approved", icon: CheckCircle2, color: "text-green-800" },
  reverted: { label: "Reverted", icon: RotateCcw, color: "text-orange-700" },
  rejected: { label: "Rejected", icon: XCircle, color: "text-red-700" },
  cancelled: { label: "Cancelled", icon: XCircle, color: "text-gray-600" },
  member_added: { label: "Member added", icon: CircleDot, color: "text-gray-700" },
  member_removed: { label: "Member removed", icon: CircleDot, color: "text-gray-700" },
};

function when(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "—";
}

function TimelineModal({ row, onClose }: { row: RequestRow; onClose: () => void }) {
  const qc = useQueryClient();
  const { data, isLoading } = useQuery<RequestRow & { timeline: TimelineEntry[] }>({
    queryKey: ["ams-request", row.module, row.id],
    queryFn: async () => {
      const res = (await api.get(`/requests/${row.module}/${row.id}`)).data;
      qc.invalidateQueries({ queryKey: ["ams-requests"] });   // opening it moves it from New to Pending
      return res;
    },
  });
  const d = data ?? row;
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4" onClick={onClose}>
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-2xl max-h-[90vh] overflow-y-auto p-6 space-y-4" onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-3">
          <div>
            <p className="text-xs font-semibold text-[#0D6E6E] uppercase tracking-wide">{d.module_label}</p>
            <h2 className="text-xl font-bold text-gray-900">{d.title}</h2>
            {d.student_name && <p className="text-sm text-gray-600">{d.student_name}{d.student_roll ? ` · ${d.student_roll}` : ""}</p>}
          </div>
          <button onClick={onClose} aria-label="Close" className="text-gray-400 hover:text-gray-700"><X size={20} /></button>
        </div>

        <div className="rounded-xl border border-gray-200 bg-gray-50 p-4 grid grid-cols-1 sm:grid-cols-3 gap-3 text-sm">
          <div><p className="text-gray-500">Status</p><span className={`inline-block mt-0.5 px-2 py-0.5 rounded-full text-xs font-semibold ${STATE_STYLE[d.state] ?? ""}`}>{d.state_label}</span></div>
          <div>
            <p className="text-gray-500">Currently with</p>
            <p className="font-semibold text-gray-900">{d.state === "in_progress" ? (d.current_stage ?? "—") : "—"}</p>
            {d.state === "in_progress" && d.current_holders.length > 0 && <p className="text-xs text-gray-600">{d.current_holders.join(", ")}</p>}
          </div>
          <div>
            <p className="text-gray-500">Approvals</p>
            <p className="font-semibold text-gray-900">{d.steps_done} of {d.steps_total} done{d.state === "in_progress" ? ` · ${d.steps_left} left` : ""}</p>
          </div>
        </div>

        <div>
          <h3 className="font-bold text-gray-900 mb-2">Timeline</h3>
          {isLoading ? <div className="py-6 flex justify-center"><Loader2 className="animate-spin text-gray-500" /></div> : (
            <ol className="relative border-l-2 border-gray-200 ml-2 space-y-4">
              {(data?.timeline ?? []).map((e, i) => {
                const a = ACTION[e.action] ?? { label: e.action, icon: CircleDot, color: "text-gray-700" };
                return (
                  <li key={i} className="ml-5">
                    <span className={`absolute -left-[11px] bg-white rounded-full ${a.color}`}><a.icon size={20} /></span>
                    <p className="text-sm"><span className={`font-semibold ${a.color}`}>{a.label}</span>
                      {e.stage && e.stage !== "Submitted" && <span className="text-gray-700"> — {e.stage}</span>}</p>
                    <p className="text-xs text-gray-600">{when(e.at)}{e.by ? ` · ${e.by}` : ""}</p>
                    {e.remark && <p className="mt-1 text-sm text-gray-800 bg-orange-50 border border-orange-200 rounded-lg px-3 py-1.5 whitespace-pre-wrap">Remark: {e.remark}</p>}
                  </li>
                );
              })}
              {d.state === "in_progress" && (
                <li className="ml-5">
                  <span className="absolute -left-[11px] bg-white rounded-full text-amber-600"><Clock size={20} /></span>
                  <p className="text-sm font-semibold text-amber-700">Waiting — {d.current_stage ?? "next approver"}</p>
                </li>
              )}
            </ol>
          )}
        </div>

        {d.href && (
          <div className="flex justify-end">
            <Link href={d.href} className="flex items-center gap-1.5 px-4 py-2 bg-[#0D6E6E] text-white rounded-xl text-sm font-semibold hover:bg-[#178F8F]">
              <ExternalLink size={15} /> Open in {d.module_label}
            </Link>
          </div>
        )}
      </div>
    </div>
  );
}

export default function RequestTrackerPage() {
  const role = useRole();
  // `?tab=` deep link (Dashboard summary). Read once from the URL; the page only renders client-side.
  const [tab, setTab] = useState<TabKey>(() => {
    const q = typeof window !== "undefined" ? new URLSearchParams(window.location.search).get("tab") : null;
    return (REQUEST_TABS.find((t) => t.key === q)?.key ?? "pending") as TabKey;
  });
  const [module, setModule] = useState("");
  // `?q=` deep link (Students → View Details): start with that search.
  const [search, setSearch] = useState(() => (typeof window !== "undefined" ? new URLSearchParams(window.location.search).get("q") ?? "" : ""));
  const [open, setOpen] = useState<RequestRow | null>(null);

  const { data: summary } = useQuery<Summary>({ queryKey: ["ams-requests", "summary"], queryFn: async () => (await api.get("/requests/summary")).data });
  const { data: rows = [], isLoading } = useQuery<RequestRow[]>({
    queryKey: ["ams-requests", tab, module, search],
    queryFn: async () => (await api.get("/requests", { params: { tab, module: module || undefined, q: search.trim() || undefined } })).data,
  });

  return (
    <div className="p-6 w-full space-y-5">
      <div>
        <h1 className="text-3xl font-bold text-gray-900">{role === "student" ? "My Requests" : "Request Tracker"}</h1>
        <p className="text-gray-700 mt-1">Every request you are part of, with its current status and full approval history.</p>
      </div>

      <div className="flex flex-wrap gap-2" role="tablist">
        {REQUEST_TABS.map((t) => (
          <button key={t.key} role="tab" aria-selected={tab === t.key} onClick={() => setTab(t.key)}
            className={`px-4 py-2 rounded-xl text-sm font-semibold border ${tab === t.key ? "bg-[#0D6E6E] text-white border-[#0D6E6E]" : "border-gray-300 text-gray-700 hover:bg-gray-50"}`}>
            {t.label}{summary ? ` (${summary.counts[t.key] ?? 0})` : ""}
          </button>
        ))}
      </div>

      <div className="flex flex-wrap gap-3">
        <select value={module} onChange={(e) => setModule(e.target.value)} aria-label="Module" className="border border-gray-200 rounded-xl px-3 py-2.5 text-sm">
          <option value="">All modules</option>
          {(summary?.modules ?? []).map((m) => <option key={m.key} value={m.key}>{m.label}</option>)}
        </select>
        <div className="relative flex-1 min-w-[220px] max-w-sm">
          <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-500" />
          <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search title, student, roll no…"
            className="w-full pl-9 pr-3 py-2.5 border border-gray-200 rounded-xl text-sm" />
        </div>
      </div>

      <div className="bg-white rounded-2xl border border-gray-200 overflow-auto">
        {isLoading ? <div className="py-16 flex justify-center"><Loader2 className="animate-spin text-gray-500" /></div>
          : rows.length === 0 ? <p className="py-16 text-center text-gray-500">No requests in this view.</p>
          : (
            <table className="w-full text-sm">
              <thead className="bg-gray-50 border-b border-gray-200">
                <tr>{["Request", "Student", "Currently with", "Approvals", "Status", "Last update", ""].map((h) => (
                  <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-700">{h}</th>))}</tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={`${r.module}:${r.id}`} className={`border-b border-gray-50 last:border-0 ${r.tabs.includes("new") ? "bg-sky-50" : r.waiting_for_me ? "bg-amber-50/40" : ""}`}>
                    <td className="px-4 py-2.5"><p className="font-medium text-gray-900">{r.tabs.includes("new") && <span className="mr-1.5 px-1.5 py-0.5 rounded bg-sky-600 text-white text-xs font-semibold">New</span>}{r.title}</p><p className="text-xs text-gray-500">{r.module_label}{r.resubmitted ? " · resubmitted" : ""}</p></td>
                    <td className="px-4 py-2.5 text-gray-700">{r.student_name ?? r.initiated_by ?? "—"}</td>
                    <td className="px-4 py-2.5 text-gray-700">
                      {r.state === "in_progress" ? (<>{r.current_stage ?? "—"}{r.waiting_for_me && <span className="ml-1.5 px-1.5 py-0.5 rounded bg-amber-200 text-amber-900 text-xs font-semibold">You</span>}</>) : "—"}
                    </td>
                    <td className="px-4 py-2.5 text-gray-700">{r.steps_done}/{r.steps_total}{r.state === "in_progress" ? ` · ${r.steps_left} left` : ""}</td>
                    <td className="px-4 py-2.5"><span className={`px-2 py-0.5 rounded-full text-xs font-semibold ${STATE_STYLE[r.state] ?? ""}`}>{r.state_label}</span></td>
                    <td className="px-4 py-2.5 text-gray-600 whitespace-nowrap">{when(r.updated_at)}</td>
                    <td className="px-4 py-2.5"><button onClick={() => setOpen(r)} className="px-3 py-1.5 bg-[#0D6E6E] text-white rounded-lg text-xs font-semibold hover:bg-[#178F8F]">Track</button></td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
      </div>
      {open && <TimelineModal row={open} onClose={() => setOpen(null)} />}
    </div>
  );
}
