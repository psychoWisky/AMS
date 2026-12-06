"use client";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/services/api";

// Student-facing notice from the SAP academic-progression gate. The backend is authoritative (it refuses the registration itself with the same message); this banner
// only explains in advance. Nothing is shown when the student is fine or the check is unavailable.
interface Gate { state: "ok" | "info" | "blocked"; code: string; message: string }

export function SapGateBanner() {
  const { data } = useQuery<Gate>({ queryKey: ["ams-sap-gate"], queryFn: async () => (await api.get("/enrollment/sap-gate")).data, retry: false });
  if (!data || data.state === "ok") return null;
  const cls = data.state === "blocked" ? "bg-amber-50 border-amber-300 text-amber-900" : "bg-blue-50 border-blue-200 text-blue-900";
  return (
    <div data-testid="sap-gate-banner" role="status" className={`border rounded-2xl p-4 mb-6 text-sm ${cls}`}>
      <span className="font-bold">{data.state === "blocked" ? "Course registration is on hold:" : "Note:"}</span> {data.message}
    </div>
  );
}
