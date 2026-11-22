"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtDate } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, Field, inputCls, Modal, RemarkDialog, Table, td } from "@/components/sap/ui";

// SAP Administrator — programme-specific ORIGINAL admission batches, and two-person batch corrections (requester != approver, enforced by the backend).
const { api } = SAP_PORTALS.admin;

interface Programme { id: string; name: string }
interface Calendar { id: string; name: string; academic_year: string }
interface Batch { id: string; programme_id: string; admission_calendar_id: string; name: string; status: string; students: number }
interface Correction { id: string; student_id: string; from_batch_id: string; to_batch_id: string; reason: string; status: string; requested_by: string; requested_at: string; decision_remark: string | null }

export default function BatchesPage() {
  const qc = useQueryClient();
  const [tab, setTab] = useState<"batches" | "corrections">("batches");
  const [creating, setCreating] = useState(false);
  const [rejecting, setRejecting] = useState<string | null>(null);
  const progs = useQuery<Programme[]>({ queryKey: ["sap", "admin", "programmes"], queryFn: async () => (await api.get("/sap/admin/lookups/programmes")).data });
  const cals = useQuery<Calendar[]>({ queryKey: ["sap", "admin", "calendars"], queryFn: async () => (await api.get("/sap/admin/lookups/calendars")).data });
  const batches = useQuery<Batch[]>({ queryKey: ["sap", "admin", "batches"], queryFn: async () => (await api.get("/sap/admin/batches")).data });
  const corrections = useQuery<Correction[]>({ queryKey: ["sap", "admin", "corrections"], queryFn: async () => (await api.get("/sap/admin/batch-corrections")).data });
  const me = useQuery<{ id: string }>({ queryKey: ["sap", "admin", "me"], queryFn: async () => (await api.get("/sap/auth/me")).data });
  const decide = useMutation({
    mutationFn: async ({ id, verb, remark }: { id: string; verb: "approve" | "reject"; remark?: string }) => (await api.post(`/sap/admin/batch-corrections/${id}/${verb}`, { remark: remark ?? null })).data,
    onSuccess: () => { toast.success("Decision recorded."); qc.invalidateQueries({ queryKey: ["sap", "admin"] }); },
    onError: (e) => errToast(e, "Could not record the decision."),
  });
  const pn = (id: string) => progs.data?.find((p) => p.id === id)?.name ?? id;
  const bn = (id: string) => batches.data?.find((b) => b.id === id)?.name ?? id.slice(0, 8);

  return (
    <div className="max-w-5xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Batches</h1>
      <div className="flex gap-2 mb-4">
        <Btn tone={tab === "batches" ? "primary" : "secondary"} onClick={() => setTab("batches")}>Original batches</Btn>
        <Btn tone={tab === "corrections" ? "primary" : "secondary"} onClick={() => setTab("corrections")}>Corrections ({corrections.data?.filter((c) => c.status === "pending").length ?? 0} pending)</Btn>
      </div>
      {tab === "batches" ? (
        <Card title="Programme-specific original admission batches" actions={<Btn onClick={() => setCreating(true)}>New batch</Btn>}>
          {batches.data?.length ? (
            <Table head={["Programme", "Batch", "Admission calendar", "Status", "Students"]}>
              {batches.data.map((b) => (
                <tr key={b.id} className="border-b border-gray-100"><td className={td}>{pn(b.programme_id)}</td><td className={td}>{b.name}</td>
                  <td className={td}>{cals.data?.find((c) => c.id === b.admission_calendar_id)?.name ?? "—"}</td><td className={td}><Badge status={b.status} /></td><td className={td}>{b.students}</td></tr>
              ))}
            </Table>
          ) : <Empty>No batches yet.</Empty>}
          <p className="text-xs text-gray-500 mt-3">A student&apos;s batch is their original admission cohort. It is assigned by an administrator and never derived from AMS student fields; changing it needs a correction approved by a second administrator.</p>
        </Card>
      ) : (
        <Card title="Batch corrections">
          {corrections.data?.length ? (
            <Table head={["Requested", "Student", "From → To", "Reason", "Status", ""]}>
              {corrections.data.map((c) => (
                <tr key={c.id} className="border-b border-gray-100">
                  <td className={td}>{fmtDate(c.requested_at)}</td><td className={td}>{c.student_id.slice(0, 8)}…</td><td className={td}>{bn(c.from_batch_id)} → {bn(c.to_batch_id)}</td>
                  <td className={td}>{c.reason}{c.decision_remark ? <div className="text-xs text-gray-500">Decision: {c.decision_remark}</div> : null}</td><td className={td}><Badge status={c.status} /></td>
                  <td className={`${td} flex gap-2`}>
                    {c.status === "pending" && c.requested_by !== me.data?.id && (<><Btn onClick={() => decide.mutate({ id: c.id, verb: "approve" })}>Approve</Btn><Btn tone="danger" onClick={() => setRejecting(c.id)}>Reject</Btn></>)}
                    {c.status === "pending" && c.requested_by === me.data?.id && <span className="text-xs text-gray-500">Awaiting a second administrator</span>}
                  </td>
                </tr>
              ))}
            </Table>
          ) : <Empty>No corrections.</Empty>}
        </Card>
      )}
      {creating && <CreateBatch programmes={progs.data ?? []} calendars={cals.data ?? []} onClose={() => setCreating(false)} onDone={() => { setCreating(false); qc.invalidateQueries({ queryKey: ["sap", "admin", "batches"] }); }} />}
      {rejecting && <RemarkDialog title="Reject correction" prompt="Reason for rejecting" confirmLabel="Reject" onClose={() => setRejecting(null)} onSubmit={(remark) => decide.mutateAsync({ id: rejecting, verb: "reject", remark })} />}
    </div>
  );
}

function CreateBatch({ programmes, calendars, onClose, onDone }: { programmes: Programme[]; calendars: Calendar[]; onClose: () => void; onDone: () => void }) {
  const [programmeId, setProgrammeId] = useState("");
  const [calendarId, setCalendarId] = useState("");
  const [name, setName] = useState("");
  const create = useMutation({
    mutationFn: async () => (await api.post("/sap/admin/batches", { programme_id: programmeId, admission_calendar_id: calendarId, name })).data,
    onSuccess: () => { toast.success("Batch created."); onDone(); }, onError: (e) => errToast(e, "Could not create the batch."),
  });
  return (
    <Modal title="New original admission batch" onClose={onClose}>
      <Field label="Programme"><select className={inputCls} value={programmeId} onChange={(e) => setProgrammeId(e.target.value)}><option value="">Select…</option>{programmes.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></Field>
      <Field label="Admission academic year"><select className={inputCls} value={calendarId} onChange={(e) => setCalendarId(e.target.value)}><option value="">Select…</option>{calendars.map((c) => <option key={c.id} value={c.id}>{c.name} ({c.academic_year})</option>)}</select></Field>
      <Field label="Batch name"><input className={inputCls} value={name} onChange={(e) => setName(e.target.value)} /></Field>
      <div className="flex justify-end gap-2"><Btn tone="secondary" onClick={onClose}>Cancel</Btn><Btn onClick={() => create.mutate()} disabled={!programmeId || !calendarId || !name.trim() || create.isPending}>Create</Btn></div>
    </Modal>
  );
}
