"use client";
import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { toast } from "sonner";
import { Loader2, X } from "lucide-react";
import { api, blobErrorMessage, viewFileInNewTab } from "@/services/api";
import { apiErrorMessage } from "@/components/ui/thesis-parts";

// The External Examiner's evaluation (PG-29 report, marks, remuneration details, optional marked-up thesis). The same form is used by the
// examiner and by the Incharge Academic Cell doing it on the examiner's behalf.

interface FormDef {
  acceptance: Record<string, string>; publication: Record<string, string>;
  sections: { number: string; title: string; questions: { key: string; text: string }[] }[];
}

export async function openThesisDocument(path: string) {
  try { await viewFileInNewTab(path); }
  catch (e) { toast.error(await blobErrorMessage(e, "Could not open the document.")); }
}

const field = "w-full border border-gray-300 rounded-xl px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]";
const label = "block text-sm font-semibold text-gray-700 mb-1";

export function EvaluationFormModal({ thesisId, evaluationId, examinerName, onBehalf, onClose, onDone }: {
  thesisId: string; evaluationId: string; examinerName: string; onBehalf?: boolean; onClose: () => void; onDone: () => void;
}) {
  const { data: def } = useQuery<FormDef>({ queryKey: ["ams-thesis-evaluation-form"], queryFn: async () => (await api.get("/thesis/evaluation-form")).data });
  const [v, setV] = useState<Record<string, string>>({});
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [file, setFile] = useState<File | null>(null);
  const set = (k: string) => (e: { target: { value: string } }) => setV((x) => ({ ...x, [k]: e.target.value }));

  const submit = useMutation({
    mutationFn: async () => {
      const base = `/thesis/${thesisId}/evaluations/${evaluationId}`;
      if (file) {
        const fd = new FormData(); fd.append("file", file);
        await api.post(`${base}/evaluated-thesis`, fd, { headers: { "Content-Type": "multipart/form-data" } });
      }
      return api.post(`${base}/submit`, { ...v, comments: v.comments ?? "", ifsc: (v.ifsc ?? "").trim().toUpperCase(), answers });
    },
    onSuccess: () => { toast.success("Evaluation submitted to the Incharge Academic Cell."); onDone(); onClose(); },
    onError: (e) => toast.error(apiErrorMessage(e, "Please check the marks (0-100), account number and IFSC code.")),
  });

  const text = (k: string, title: string, props: React.InputHTMLAttributes<HTMLInputElement> = {}) => (
    <div><label className={label} htmlFor={`ev-${k}`}>{title}</label><input id={`ev-${k}`} required className={field} value={v[k] ?? ""} onChange={set(k)} {...props} /></div>
  );
  const area = (k: string, title: string, required = true) => (
    <div><label className={label} htmlFor={`ev-${k}`}>{title}</label><textarea id={`ev-${k}`} rows={2} required={required} className={field} value={v[k] ?? ""} onChange={set(k)} /></div>
  );
  const choice = (k: string, title: string, options: Record<string, string>) => (
    <fieldset><legend className={label}>{title}</legend>
      {Object.entries(options).map(([value, labelText]) => (
        <label key={value} className="flex items-start gap-2 text-sm py-0.5"><input type="radio" name={k} required value={value} checked={v[k] === value} onChange={set(k)} className="mt-1" />{labelText}</label>
      ))}
    </fieldset>
  );

  return (
    <div className="fixed inset-0 bg-black/40 flex items-center justify-center z-[60] p-4">
      <div role="dialog" aria-modal="true" aria-label="Thesis evaluation" className="bg-white rounded-2xl max-w-3xl w-full max-h-[92vh] overflow-y-auto p-6">
        <div className="flex items-start justify-between gap-3 mb-4">
          <div>
            <h2 className="text-xl font-bold text-gray-900">Thesis Evaluation</h2>
            <p className="text-sm text-gray-600">{onBehalf ? `Entering on behalf of ${examinerName}. The documents will say so.` : "Your report, marks and remuneration details."}</p>
          </div>
          <button type="button" onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
        </div>
        {!def ? <Loader2 className="animate-spin text-gray-600" /> : (
          <form className="space-y-5" onSubmit={(e) => { e.preventDefault(); if (confirm("Submit this evaluation? It cannot be changed afterwards.")) submit.mutate(); }}>
            {choice("acceptance", "A. Acceptance of the thesis", def.acceptance)}
            {choice("publication", "B. Fitness of the thesis for publication", def.publication)}
            {def.sections.map((s) => (
              <div key={s.number} className="space-y-2">
                <h3 className="font-bold text-gray-800">{s.number}. {s.title}</h3>
                {s.questions.map((q, i) => (
                  <div key={q.key}>
                    <label className="block text-sm text-gray-700 mb-1" htmlFor={`ev-${q.key}`}>{i + 1}. {q.text}</label>
                    <textarea id={`ev-${q.key}`} rows={1} required className={field} value={answers[q.key] ?? ""} onChange={(e) => setAnswers((a) => ({ ...a, [q.key]: e.target.value }))} />
                  </div>
                ))}
              </div>
            ))}
            <h3 className="font-bold text-gray-800">Language and Grammar</h3>
            {area("correctness", "I. Correctness")}
            {area("improvements", "II. Improvements suggested")}
            {area("comments", "Additional comments (optional)", false)}
            <div>
              <label className={label} htmlFor="ev-file">Marked-up thesis, .docx (optional)</label>
              <input id="ev-file" type="file" accept=".docx" onChange={(e) => setFile(e.target.files?.[0] ?? null)} className="text-sm" />
            </div>
            <h3 className="font-bold text-gray-800">Gradesheet</h3>
            {text("marks", "Marks obtained (out of 100)", { type: "number", min: 0, max: 100, step: "0.01" })}
            <h3 className="font-bold text-gray-800">Remuneration — bank details</h3>
            <div className="grid sm:grid-cols-2 gap-3">
              {text("account_no", "Savings account number", { inputMode: "numeric", pattern: "\\d{6,20}" })}
              {text("ifsc", "IFSC code", { maxLength: 11 })}
              {text("bank_name", "Bank name")}
              {text("branch", "Branch")}
            </div>
            <button type="submit" disabled={submit.isPending} className="w-full py-2.5 bg-[#0D6E6E] text-white rounded-xl font-bold hover:bg-[#178F8F] disabled:opacity-50">
              {submit.isPending ? "Submitting…" : "Submit to Incharge Academic Cell"}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}
