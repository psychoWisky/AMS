"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { layoutTerms } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, Field, inputCls, Modal, Table, td } from "@/components/sap/ui";

// SAP Administrator — programme semester structures: versioned, validated, immutable once active (changes = a new cloned version).
const { api } = SAP_PORTALS.admin;

interface Programme { id: string; name: string; code: string }
interface Term { id?: string; sequence_no: number; year_no: number; term_in_year: number; label: string; duration_months: number | null; is_final: boolean }
interface Structure { id: string; programme_id: string; name: string; version: number; status: string; bound_students: number; terms?: Term[] }

export default function StructuresPage() {
  const qc = useQueryClient();
  const [programme, setProgramme] = useState("");
  const [creating, setCreating] = useState(false);
  const [viewing, setViewing] = useState<string | null>(null);
  const progs = useQuery<Programme[]>({ queryKey: ["sap", "admin", "programmes"], queryFn: async () => (await api.get("/sap/admin/lookups/programmes")).data });
  const list = useQuery<Structure[]>({
    queryKey: ["sap", "admin", "structures", programme],
    queryFn: async () => (await api.get("/sap/admin/programme-structures", { params: programme ? { programme_id: programme } : {} })).data,
  });
  const action = useMutation({
    mutationFn: async ({ id, verb }: { id: string; verb: "activate" | "clone" | "retire" }) => (await api.post(`/sap/admin/programme-structures/${id}/${verb}`)).data,
    onSuccess: () => { toast.success("Done."); qc.invalidateQueries({ queryKey: ["sap", "admin", "structures"] }); },
    onError: (e) => errToast(e, "The action failed."),
  });
  const pname = (id: string) => progs.data?.find((p) => p.id === id)?.name ?? id;

  return (
    <div className="max-w-5xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Programme semester structures</h1>
      <Card title="Structures" actions={<Btn onClick={() => setCreating(true)}>New structure</Btn>}>
        <Field label="Programme"><select className={inputCls} value={programme} onChange={(e) => setProgramme(e.target.value)}>
          <option value="">All programmes</option>{progs.data?.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
        </select></Field>
        {list.data?.length ? (
          <Table head={["Programme", "Name", "Version", "Status", "Students", ""]}>
            {list.data.map((s) => (
              <tr key={s.id} className="border-b border-gray-100">
                <td className={td}>{pname(s.programme_id)}</td><td className={td}>{s.name}</td><td className={td}>v{s.version}</td>
                <td className={td}><Badge status={s.status} /></td><td className={td}>{s.bound_students}</td>
                <td className={`${td} flex gap-2 flex-wrap`}>
                  <Btn tone="secondary" onClick={() => setViewing(s.id)}>Terms</Btn>
                  {s.status === "draft" && <Btn onClick={() => action.mutate({ id: s.id, verb: "activate" })}>Activate</Btn>}
                  <Btn tone="secondary" onClick={() => action.mutate({ id: s.id, verb: "clone" })}>New version</Btn>
                  {s.status === "active" && <Btn tone="danger" onClick={() => action.mutate({ id: s.id, verb: "retire" })}>Retire</Btn>}
                </td>
              </tr>
            ))}
          </Table>
        ) : <Empty>{list.isLoading ? "Loading…" : "No structures yet."}</Empty>}
      </Card>
      {creating && <CreateStructure programmes={progs.data ?? []} onClose={() => setCreating(false)} onDone={() => { setCreating(false); qc.invalidateQueries({ queryKey: ["sap", "admin", "structures"] }); }} />}
      {viewing && <ViewStructure id={viewing} onClose={() => setViewing(null)} />}
    </div>
  );
}

function ViewStructure({ id, onClose }: { id: string; onClose: () => void }) {
  const q = useQuery<Structure>({ queryKey: ["sap", "admin", "structure", id], queryFn: async () => (await api.get(`/sap/admin/programme-structures/${id}`)).data });
  return (
    <Modal title={q.data ? `${q.data.name} — v${q.data.version}` : "Structure"} onClose={onClose}>
      {q.data && (
        <Table head={["#", "Year", "Term", "Label", "Months", "Final"]}>
          {q.data.terms?.map((t) => (
            <tr key={t.sequence_no} className="border-b border-gray-100"><td className={td}>{t.sequence_no}</td><td className={td}>{t.year_no}</td><td className={td}>{t.term_in_year}</td>
              <td className={td}>{t.label}</td><td className={td}>{t.duration_months ?? "—"}</td><td className={td}>{t.is_final ? "Yes" : ""}</td></tr>
          ))}
        </Table>
      )}
    </Modal>
  );
}

function CreateStructure({ programmes, onClose, onDone }: { programmes: Programme[]; onClose: () => void; onDone: () => void }) {
  const [programmeId, setProgrammeId] = useState("");
  const [name, setName] = useState("");
  const [count, setCount] = useState(8);
  const [perYear, setPerYear] = useState(2);
  const [labels, setLabels] = useState<Record<number, string>>({});
  const [months, setMonths] = useState<Record<number, string>>({});
  const rows = layoutTerms(count, perYear);
  const create = useMutation({
    mutationFn: async () => (await api.post("/sap/admin/programme-structures", {
      programme_id: programmeId, name,
      terms: rows.map((r) => ({ ...r, label: (labels[r.sequence_no] ?? `Year ${r.year_no} Term ${r.term_in_year}`).trim(), duration_months: months[r.sequence_no] ? Number(months[r.sequence_no]) : null, is_final: r.sequence_no === rows.length })),
    })).data,
    onSuccess: () => { toast.success("Draft structure created. Activate it when it is correct."); onDone(); },
    onError: (e) => errToast(e, "Could not create the structure."),
  });
  return (
    <Modal title="New programme structure" onClose={onClose} wide>
      <div className="grid md:grid-cols-2 gap-x-4">
        <Field label="Programme"><select className={inputCls} value={programmeId} onChange={(e) => setProgrammeId(e.target.value)}><option value="">Select…</option>{programmes.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></Field>
        <Field label="Structure name"><input className={inputCls} value={name} onChange={(e) => setName(e.target.value)} /></Field>
        <Field label="Number of terms"><input type="number" min={1} max={30} className={inputCls} value={count} onChange={(e) => setCount(Number(e.target.value))} /></Field>
        <Field label="Terms per year"><input type="number" min={1} max={6} className={inputCls} value={perYear} onChange={(e) => setPerYear(Number(e.target.value))} /></Field>
      </div>
      <Table head={["#", "Year", "Term", "Label", "Months (optional)"]}>
        {rows.map((r) => (
          <tr key={r.sequence_no} className="border-b border-gray-100">
            <td className={td}>{r.sequence_no}</td><td className={td}>{r.year_no}</td><td className={td}>{r.term_in_year}</td>
            <td className={td}><input className={inputCls} placeholder={`Year ${r.year_no} Term ${r.term_in_year}`} value={labels[r.sequence_no] ?? ""} onChange={(e) => setLabels({ ...labels, [r.sequence_no]: e.target.value })} /></td>
            <td className={td}><input type="number" min={1} className={inputCls} value={months[r.sequence_no] ?? ""} onChange={(e) => setMonths({ ...months, [r.sequence_no]: e.target.value })} /></td>
          </tr>
        ))}
      </Table>
      <p className="text-xs text-gray-500 mb-3">The last term is the programme&apos;s final term. The structure&apos;s real terms are defined by AVFU; nothing is assumed here.</p>
      <div className="flex justify-end gap-2"><Btn tone="secondary" onClick={onClose}>Cancel</Btn><Btn onClick={() => create.mutate()} disabled={!programmeId || !name.trim() || rows.length === 0 || create.isPending}>Create draft</Btn></div>
    </Modal>
  );
}
