"use client";
import { useQuery } from "@tanstack/react-query";
import { Loader2, X } from "lucide-react";
import { api } from "@/services/api";
import { apiErrorMessage } from "@/components/ui/gradesheet-parts";

// Every stored version of a result. A repeated semester does not overwrite the earlier result: the old version stays here, marked superseded, and the new one is
// the one the CGPA uses.
interface VersionLine { course_number: string; course_title: string; grade_letter: string; credits: number | null }
interface Version { id: string; version: number; source: string; result_status: string; gpa: string | null; withheld: boolean; f_count: number | null; published_at: string | null; lines: VersionLine[] }
interface Versions { result_id: string; current_version: number; current_status: string; note?: string | null; versions: Version[] }

export function ResultVersionsModal({ resultId, onClose }: { resultId: string; onClose: () => void }) {
  const { data, isLoading, isError, error } = useQuery<Versions>({ queryKey: ["ams-result-versions", resultId], queryFn: async () => (await api.get(`/results/${resultId}/versions`)).data, retry: false });
  const detail = useQuery<{ superseded_by_repeat?: boolean }>({ queryKey: ["ams-result-detail", resultId], queryFn: async () => (await api.get(`/results/${resultId}`)).data, retry: false });
  return (
    <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
      <div className="bg-white rounded-2xl shadow-2xl w-full max-w-3xl max-h-[92vh] overflow-y-auto">
        <div className="flex items-center justify-between px-6 py-4 border-b border-gray-100">
          <h3 className="text-xl font-bold text-gray-900">Result versions</h3>
          <button onClick={onClose} aria-label="Close" className="text-gray-500 hover:text-gray-800"><X size={20} /></button>
        </div>
        {isLoading ? <div className="flex items-center justify-center py-16 text-gray-600"><Loader2 className="animate-spin mr-2" />Loading…</div>
          : isError || !data ? <div className="py-14 text-center text-red-600 px-6">{apiErrorMessage(error, "The versions could not be loaded.")}</div>
          : (
            <div className="px-6 py-5 space-y-4">
              {detail.data?.superseded_by_repeat && <p className="text-sm bg-amber-50 border border-amber-300 text-amber-900 rounded-xl px-3 py-2">This result was superseded by a repeat of the semester. It is kept for the record; the repeat result is used for the CGPA.</p>}
              <p className="text-sm text-gray-700">Current version: <b>{data.current_version}</b> ({data.current_status})</p>
              {data.note && <p className="text-sm bg-gray-50 border border-gray-200 text-gray-700 rounded-xl px-3 py-2">{data.note}</p>}
              {data.versions.map((v) => (
                <div key={v.id} className="border border-gray-200 rounded-xl p-3">
                  <p className="text-sm font-semibold">Version {v.version}{v.version === data.current_version && <span className="ml-2 text-xs text-green-700">current</span>} · {v.source.replace(/_/g, " ")} · {v.result_status.replace(/_/g, " ")}{v.withheld ? " · withheld" : ""}</p>
                  <p className="text-xs text-gray-600 mb-2">GPA {v.gpa ?? "—"} · F grades {v.f_count ?? "—"}{v.published_at ? ` · published ${new Date(v.published_at).toLocaleDateString()}` : ""}</p>
                  <table className="w-full text-sm"><tbody>
                    {v.lines.map((l) => <tr key={l.course_number} className="border-t border-gray-100"><td className="py-1 font-mono">{l.course_number}</td><td className="py-1">{l.course_title}</td><td className="py-1 text-right">{l.grade_letter}</td></tr>)}
                  </tbody></table>
                </div>
              ))}
            </div>
          )}
      </div>
    </div>
  );
}
