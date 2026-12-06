"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtDate } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, Field, inputCls, Modal, RemarkDialog, Table, td } from "@/components/sap/ui";

// SAP Administrator — repeat students. A "Repeat Student" is a Master's / PhD student whose F-grade count in the semester just finished is over the limit, so the semester
// must be taken again with a later batch. This is NOT a "Repeat gradesheet" (a re-examination result type). Placement never moves anyone silently: an administrator
// chooses the target batch and writes a remark; the student then applies through the normal admission window of that batch.
const { api } = SAP_PORTALS.admin;

interface Identified { student_id: string; name: string; roll: string | null; batch: string | null; repeat_term: string | null; ams_semester: string | null; standing: { f_count: number | null; limit: number | null } | null }
interface Placement { id: string; student_id: string; student: string; roll: string | null; status: string; remark: string | null; placed_at: string | null; original_batch: string | null; target_batch: string | null; repeat_term: string | null; window: { id: string; status: string; name: string } | null; waiting: "ok" | "window_not_created" | "window_not_open"; admission_id: string | null }
interface Suggestion { batch_id: string; name: string; academic_year: string; window: { status: string; name: string } | null }

const WAIT: Record<string, string> = {
  ok: "Admission is open: the student can apply now.",
  window_not_created: "Waiting: no admission window exists yet for the target batch. Create one on the Windows page.",
  window_not_open: "Waiting: the target batch's admission window has not been opened yet.",
};

export default function RepeatStudentsPage() {
  const qc = useQueryClient();
  const [place, setPlace] = useState<Identified | null>(null);
  const [cancel, setCancel] = useState<Placement | null>(null);
  const q = useQuery<{ identified: Identified[]; placements: Placement[] }>({ queryKey: ["sap", "admin", "repeat-students"], queryFn: async () => (await api.get("/sap/admin/repeat-students")).data });
  const cancelM = useMutation({
    mutationFn: async ({ id, remark }: { id: string; remark: string }) => (await api.post(`/sap/admin/repeat-placements/${id}/cancel`, { remark })).data,
    onSuccess: () => { toast.success("Placement cancelled."); qc.invalidateQueries({ queryKey: ["sap", "admin"] }); },
    onError: (e) => errToast(e, "Could not cancel the placement."),
  });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-2">Repeat students</h1>
      <p className="text-sm text-gray-700 mb-4">A Repeat student must take the semester again with a later batch. This is not the same as a Repeat gradesheet, which is a re-examination result.</p>
      <Card title="Identified students (not yet placed)">
        {q.data?.identified.length ? (
          <Table head={["Student", "Batch", "Semester to repeat", "F grades", ""]}>
            {q.data.identified.map((s) => (
              <tr key={s.student_id} className="border-b border-gray-100">
                <td className={td}>{s.name}<div className="text-xs text-gray-500">{s.roll}</div></td><td className={td}>{s.batch ?? "—"}</td><td className={td}>{s.repeat_term ?? "—"}{s.ams_semester && <div className="text-xs text-gray-500">{s.ams_semester}</div>}</td>
                <td className={td}>{s.standing?.f_count != null ? `${s.standing.f_count} F of ${s.standing.limit}` : "—"}</td><td className={td}><Btn onClick={() => setPlace(s)}>Place</Btn></td>
              </tr>
            ))}
          </Table>
        ) : <Empty>{q.isLoading ? "Loading…" : "No students are waiting to be placed."}</Empty>}
      </Card>
      <Card title="Placements">
        {q.data?.placements.length ? (
          <Table head={["Student", "Status", "Original → target batch", "Semester", "Admission", "Remark", ""]}>
            {q.data.placements.map((p) => (
              <tr key={p.id} className="border-b border-gray-100">
                <td className={td}>{p.student}<div className="text-xs text-gray-500">{p.roll}</div></td><td className={td}><Badge status={p.status} /></td>
                <td className={td}>{p.original_batch ?? "—"} → {p.target_batch ?? "—"}</td><td className={td}>{p.repeat_term ?? "—"}</td>
                <td className={td}>{["placed", "applied"].includes(p.status) ? <span className="text-xs">{WAIT[p.waiting]}</span> : "—"}{p.placed_at && <div className="text-xs text-gray-500">{fmtDate(p.placed_at)}</div>}</td>
                <td className={td}>{p.remark ?? "—"}</td>
                <td className={td}>{p.status === "placed" && <Btn tone="danger" onClick={() => setCancel(p)}>Cancel</Btn>}</td>
              </tr>
            ))}
          </Table>
        ) : <Empty>{q.isLoading ? "Loading…" : "No placements yet."}</Empty>}
      </Card>
      {place && <PlaceDialog s={place} onClose={() => setPlace(null)} />}
      {cancel && <RemarkDialog title="Cancel placement" prompt="Why is this placement being cancelled? The student returns to the waiting list." confirmLabel="Cancel placement" onClose={() => setCancel(null)} onSubmit={(remark) => cancelM.mutateAsync({ id: cancel.id, remark })} />}
    </div>
  );
}

function PlaceDialog({ s, onClose }: { s: Identified; onClose: () => void }) {
  const qc = useQueryClient();
  const [batch, setBatch] = useState("");
  const [remark, setRemark] = useState("");
  const sug = useQuery<Suggestion[]>({ queryKey: ["sap", "admin", "repeat-suggestions", s.student_id], queryFn: async () => (await api.get(`/sap/admin/repeat-students/${s.student_id}/suggestions`)).data });
  const place = useMutation({
    mutationFn: async () => (await api.post(`/sap/admin/repeat-students/${s.student_id}/place`, { target_batch_id: batch, remark })).data,
    onSuccess: () => { toast.success("Student placed."); qc.invalidateQueries({ queryKey: ["sap", "admin"] }); onClose(); },
    onError: (e) => errToast(e, "Could not place the student."),
  });
  return (
    <Modal title={`Place ${s.name}`} onClose={onClose}>
      <p className="text-sm text-gray-700 mb-2">Choose the later batch this student will join to repeat <b>{s.repeat_term ?? "the semester"}</b>.</p>
      <div className="space-y-1 mb-3">
        {sug.data?.map((b) => (
          <label key={b.batch_id} className="flex items-start gap-2 text-sm">
            <input type="radio" name="target-batch" checked={batch === b.batch_id} onChange={() => setBatch(b.batch_id)} />
            <span>{b.name} · {b.academic_year}<span className="block text-xs text-gray-500">{b.window ? `Window: ${b.window.name} (${b.window.status})` : "No admission window yet"}</span></span>
          </label>
        ))}
        {!sug.data?.length && <Empty>{sug.isLoading ? "Loading…" : "No later batch of this programme exists yet. Create one on the Batches page."}</Empty>}
      </div>
      <Field label="Remark (required)"><textarea className={inputCls} rows={2} value={remark} onChange={(e) => setRemark(e.target.value)} /></Field>
      <Btn onClick={() => place.mutate()} disabled={!batch || !remark.trim() || place.isPending}>Place student</Btn>
    </Modal>
  );
}
