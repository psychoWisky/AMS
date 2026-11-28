"use client";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import Link from "next/link";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { ADMISSION_STATUS_LABEL } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast } from "@/components/sap/ui";

// SAP Student — semester admission overview: where you stand, the windows you are eligible for, and your applications.
// Eligibility, windows and every status are decided by the university; this page can only apply.
const { api } = SAP_PORTALS.student;

interface Status {
  student: { name: string; roll: string | null }; profile: { batch: string | null } | null; current_term: { label: string } | null;
  windows: { id: string; name: string; status: string; target_term: string | null; admission_id: string | null; admission_status: string | null; can_apply: boolean }[];
}

export default function AdmissionOverview() {
  const qc = useQueryClient();
  const st = useQuery<Status>({ queryKey: ["sap", "student", "status"], queryFn: async () => (await api.get("/sap/student/status")).data });
  const apply = useMutation({
    mutationFn: async (window_id: string) => (await api.post("/sap/student/admissions", { window_id })).data as { id: string },
    onSuccess: () => { toast.success("Application submitted. Next: upload your clearance form."); qc.invalidateQueries({ queryKey: ["sap", "student"] }); },
    onError: (e) => errToast(e, "Could not submit the application."),
  });
  const s = st.data;
  return (
    <div className="max-w-3xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Semester admission</h1>
      <Card title="Your academic position">
        {s ? (
          s.profile ? <p className="text-gray-800">Batch <b>{s.profile.batch}</b> · current term <b>{s.current_term?.label ?? "not recorded"}</b>. Your position is maintained by the university; you cannot change it.</p>
            : <p className="text-gray-700">Your academic position has not been recorded yet. Please contact the administrator.</p>
        ) : <p className="text-gray-600">Loading…</p>}
      </Card>
      <Card title="Admission windows for you">
        {s?.windows.length ? s.windows.map((w) => (
          <div key={w.id} className="flex items-center justify-between gap-3 border-b border-gray-100 py-3">
            <div><div className="font-semibold">{w.name}</div><div className="text-sm text-gray-600">Admission to {w.target_term} · window <Badge status={w.status} /></div></div>
            {w.admission_id ? <Link href={`/sap/admission/${w.admission_id}`} className="text-sm text-[#0D6E6E] underline">{w.admission_status && <Badge status={w.admission_status} map={ADMISSION_STATUS_LABEL} />} Open</Link>
              : w.can_apply ? <Btn onClick={() => apply.mutate(w.id)} disabled={apply.isPending}>Apply</Btn> : <span className="text-sm text-gray-500">Window closed</span>}
          </div>
        )) : <Empty>{st.isLoading ? "Loading…" : "You have not been confirmed as eligible for any admission window yet."}</Empty>}
      </Card>
    </div>
  );
}
