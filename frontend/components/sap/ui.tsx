"use client";
import { useState } from "react";
import type { AxiosInstance } from "axios";
import { X } from "lucide-react";
import { toast } from "sonner";
import { label, toneOf, type Tone } from "@/lib/sap/format";
import { sapErrorText } from "@/lib/sap/session-logic";

// SAP Phase 2 — small presentational primitives shared by both SAP portals. No AMS client, store or component is used here.

const TONE_CLASS: Record<Tone, string> = {
  gray: "bg-gray-100 text-gray-700", blue: "bg-blue-100 text-blue-800", green: "bg-green-100 text-green-800",
  amber: "bg-amber-100 text-amber-800", red: "bg-red-100 text-red-800",
};

export function Badge({ status, map }: { status: string | null | undefined; map?: Record<string, string> }) {
  return <span className={`inline-block text-xs font-semibold px-2 py-0.5 rounded-full ${TONE_CLASS[toneOf(status)]}`}>{map ? label(map, status) : (status ?? "—").replace(/_/g, " ")}</span>;
}

export function Card({ title, actions, children }: { title?: string; actions?: React.ReactNode; children: React.ReactNode }) {
  return (
    <section className="bg-white rounded-2xl shadow p-5 mb-5">
      {(title || actions) && (
        <div className="flex items-center justify-between gap-3 mb-3">
          {title && <h2 className="text-lg font-bold text-gray-900">{title}</h2>}
          {actions}
        </div>
      )}
      {children}
    </section>
  );
}

export function Btn({ children, onClick, disabled, tone = "primary", type = "button", title }: {
  children: React.ReactNode; onClick?: () => void; disabled?: boolean; tone?: "primary" | "secondary" | "danger"; type?: "button" | "submit"; title?: string;
}) {
  const cls = tone === "primary" ? "bg-[#0D6E6E] text-white hover:bg-[#0A5858]" : tone === "danger" ? "bg-red-600 text-white hover:bg-red-700" : "bg-white text-gray-800 border border-gray-300 hover:bg-gray-50";
  return (
    <button type={type} title={title} onClick={onClick} disabled={disabled} className={`px-3 py-1.5 rounded-lg text-sm font-semibold disabled:opacity-50 disabled:cursor-not-allowed ${cls}`}>
      {children}
    </button>
  );
}

export const inputCls = "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]";

export function Field({ label: text, children, hint }: { label: string; children: React.ReactNode; hint?: string }) {
  return (
    <label className="block mb-3">
      <span className="block text-sm font-semibold text-gray-700 mb-1">{text}</span>
      {children}
      {hint && <span className="block text-xs text-gray-500 mt-1">{hint}</span>}
    </label>
  );
}

export function Modal({ title, onClose, children, wide }: { title: string; onClose: () => void; children: React.ReactNode; wide?: boolean }) {
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-start justify-center p-4 overflow-y-auto" role="dialog" aria-modal="true" aria-label={title}>
      <div className={`bg-white rounded-2xl shadow-2xl w-full ${wide ? "max-w-4xl" : "max-w-lg"} p-6 my-8`}>
        <div className="flex items-center justify-between mb-4">
          <h3 className="text-lg font-bold text-gray-900">{title}</h3>
          <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
        </div>
        {children}
      </div>
    </div>
  );
}

export function Empty({ children }: { children: React.ReactNode }) {
  return <p className="text-sm text-gray-500 py-4">{children}</p>;
}

export function Table({ head, children }: { head: string[]; children: React.ReactNode }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-sm text-left">
        <thead><tr className="border-b border-gray-200 text-gray-600">{head.map((h) => <th key={h} className="py-2 pr-4 font-semibold whitespace-nowrap">{h}</th>)}</tr></thead>
        <tbody>{children}</tbody>
      </table>
    </div>
  );
}

export const td = "py-2 pr-4 align-top";

/** Page navigation for a server-paginated list (`limit` / `offset` of the list APIs): shows the range and the TOTAL of matching records. `page` is zero-based. */
export function Pager({ page, pageSize, total, onPage }: { page: number; pageSize: number; total: number; onPage: (p: number) => void }) {
  const last = Math.max(0, Math.ceil(total / pageSize) - 1);
  const from = total === 0 ? 0 : page * pageSize + 1;
  const to = Math.min(total, (page + 1) * pageSize);
  return (
    <div className="flex items-center justify-between gap-3 mt-3 text-sm text-gray-700" data-testid="pager">
      <span data-testid="pager-range">{total === 0 ? "No records" : from > total ? `No records on this page (${total} in total)` : `Showing ${from}–${to} of ${total}`}</span>
      <div className="flex gap-2">
        <Btn tone="secondary" disabled={page <= 0} onClick={() => onPage(Math.min(page - 1, last))} title="Previous page">Previous</Btn>
        <Btn tone="secondary" disabled={page >= last} onClick={() => onPage(page + 1)} title="Next page">Next</Btn>
      </div>
    </div>
  );
}

/** Asks for a remark (mandatory unless `optional`) and runs `onSubmit(remark)`. The backend enforces the same rule. */
export function RemarkDialog({ title, prompt, confirmLabel, optional, onSubmit, onClose }: {
  title: string; prompt: string; confirmLabel: string; optional?: boolean; onSubmit: (remark: string) => Promise<unknown> | void; onClose: () => void;
}) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const valid = optional || text.trim().length > 0;
  async function go() {
    setBusy(true);
    try { await onSubmit(text.trim()); onClose(); } catch (e) {
      // Keep the dialog open so the remark is not lost. Every existing caller reports its own failure (`errToast` in its mutation's onError); an error that nobody reported
      // is reported HERE, so it can never be swallowed silently - and an error that was already reported is never reported twice.
      if (!wasReported(e)) errToast(e, "The action could not be completed.");
    } finally { setBusy(false); }
  }
  return (
    <Modal title={title} onClose={onClose}>
      <Field label={prompt} hint={optional ? "Optional." : "Required."}>
        <textarea className={inputCls} rows={4} value={text} onChange={(e) => setText(e.target.value)} />
      </Field>
      <div className="flex justify-end gap-2">
        <Btn tone="secondary" onClick={onClose}>Cancel</Btn>
        <Btn onClick={go} disabled={!valid || busy}>{confirmLabel}</Btn>
      </div>
    </Modal>
  );
}

/** Authenticated download through the portal's OWN client (no static file URLs exist). */
export async function downloadFile(api: AxiosInstance, url: string, fallbackName: string) {
  try {
    const res = await api.get(url, { responseType: "blob" });
    const cd = String(res.headers["content-disposition"] ?? "");
    const m = /filename\*=UTF-8''([^;]+)/i.exec(cd);
    const name = m ? decodeURIComponent(m[1]) : fallbackName;
    const href = URL.createObjectURL(res.data as Blob);
    const a = document.createElement("a");
    a.href = href; a.download = name; document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(href), 30_000);
  } catch (e) {
    toast.error(await blobError(e, "Could not download the file."));
  }
}

async function blobError(e: unknown, fallback: string): Promise<string> {
  const data = (e as { response?: { data?: unknown } })?.response?.data;
  if (data instanceof Blob) {
    try { const j = JSON.parse(await data.text()); if (typeof j?.detail === "string") return j.detail; } catch { /* keep fallback */ }
  }
  return sapErrorText(e, fallback);
}

const REPORTED = new WeakSet<object>();

/** True when `errToast` has already shown this error to the user. */
export function wasReported(e: unknown): boolean {
  return typeof e === "object" && e !== null && REPORTED.has(e);
}

export function errToast(e: unknown, fallback: string) {
  if (typeof e === "object" && e !== null) REPORTED.add(e);
  toast.error(sapErrorText(e, fallback));
}
