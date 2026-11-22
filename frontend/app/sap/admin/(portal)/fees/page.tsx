"use client";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtMoney } from "@/lib/sap/format";
import { Badge, Btn, Card, Empty, errToast, Field, inputCls, Modal, Table, td } from "@/components/sap/ui";

// SAP Administrator — fee components and VERSIONED fee structures. Amounts are entered by administrators (nothing is assumed here); a
// structure is a draft until activated and is never edited afterwards: a change is a new version. Issued obligations keep their own snapshot.
const { api } = SAP_PORTALS.admin;

interface Comp { id: string; code: string; name: string; is_active: boolean }
interface Named { id: string; name: string }
interface Fs { id: string; programme_id: string; calendar_id: string; term_id: string; batch_id: string | null; version: number; status: string; effective_from: string | null; effective_to: string | null; lines: { component_id: string; code: string; name: string; amount: string }[]; total: string }
interface Structure { id: string; status: string; terms?: { id: string; sequence_no: number; label: string }[] }
interface Batch { id: string; name: string }

export default function FeesPage() {
  const qc = useQueryClient();
  const [creating, setCreating] = useState(false);
  const [code, setCode] = useState("");
  const [name, setName] = useState("");
  const comps = useQuery<Comp[]>({ queryKey: ["sap", "admin", "components"], queryFn: async () => (await api.get("/sap/admin/fee-components")).data });
  const structs = useQuery<Fs[]>({ queryKey: ["sap", "admin", "fee-structures"], queryFn: async () => (await api.get("/sap/admin/fee-structures")).data });
  const progs = useQuery<Named[]>({ queryKey: ["sap", "admin", "programmes"], queryFn: async () => (await api.get("/sap/admin/lookups/programmes")).data });
  const refresh = () => qc.invalidateQueries({ queryKey: ["sap", "admin"] });
  const addComp = useMutation({ mutationFn: async () => (await api.post("/sap/admin/fee-components", { code, name })).data, onSuccess: () => { toast.success("Component added."); setCode(""); setName(""); refresh(); }, onError: (e) => errToast(e, "Could not add the component.") });
  const toggle = useMutation({ mutationFn: async (c: Comp) => (await api.patch(`/sap/admin/fee-components/${c.id}`, { is_active: !c.is_active })).data, onSuccess: refresh, onError: (e) => errToast(e, "Could not update.") });
  const act = useMutation({ mutationFn: async ({ id, verb }: { id: string; verb: "activate" | "new-version" | "retire" }) => (await api.post(`/sap/admin/fee-structures/${id}/${verb}`)).data, onSuccess: () => { toast.success("Done."); refresh(); }, onError: (e) => errToast(e, "The action failed.") });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Fees</h1>
      <Card title="Fee components">
        <div className="grid md:grid-cols-3 gap-x-4 items-end">
          <Field label="Code" hint="A-Z, 0-9, underscore"><input className={inputCls} value={code} onChange={(e) => setCode(e.target.value)} /></Field>
          <Field label="Name"><input className={inputCls} value={name} onChange={(e) => setName(e.target.value)} /></Field>
          <div className="mb-3"><Btn onClick={() => addComp.mutate()} disabled={!code.trim() || !name.trim() || addComp.isPending}>Add component</Btn></div>
        </div>
        {comps.data?.length ? <Table head={["Code", "Name", "Active", ""]}>{comps.data.map((c) => <tr key={c.id} className="border-b border-gray-100"><td className={td}>{c.code}</td><td className={td}>{c.name}</td><td className={td}><Badge status={c.is_active ? "active" : "retired"} /></td><td className={td}><Btn tone="secondary" onClick={() => toggle.mutate(c)}>{c.is_active ? "Deactivate" : "Activate"}</Btn></td></tr>)}</Table> : <Empty>No components yet.</Empty>}
      </Card>
      <Card title="Fee structures" actions={<Btn onClick={() => setCreating(true)} disabled={!comps.data?.some((c) => c.is_active)}>New fee structure</Btn>}>
        {structs.data?.length ? (
          <Table head={["Programme", "Term", "Version", "Status", "Total", "Lines", ""]}>
            {structs.data.map((s) => (
              <tr key={s.id} className="border-b border-gray-100">
                <td className={td}>{progs.data?.find((p) => p.id === s.programme_id)?.name ?? "—"}{s.batch_id ? <div className="text-xs text-gray-500">batch-specific</div> : null}</td><td className={td}>{s.term_id.slice(0, 8)}…</td><td className={td}>v{s.version}</td>
                <td className={td}><Badge status={s.status} /></td><td className={td}>{fmtMoney(s.total)}</td><td className={td}>{s.lines.map((l) => <div key={l.code} className="text-xs">{l.name}: {fmtMoney(l.amount)}</div>)}</td>
                <td className={`${td} flex gap-2 flex-wrap`}>
                  {s.status === "draft" && <Btn onClick={() => act.mutate({ id: s.id, verb: "activate" })}>Activate</Btn>}
                  <Btn tone="secondary" onClick={() => act.mutate({ id: s.id, verb: "new-version" })}>New version</Btn>
                  {s.status === "active" && <Btn tone="danger" onClick={() => act.mutate({ id: s.id, verb: "retire" })}>Retire</Btn>}
                </td>
              </tr>
            ))}
          </Table>
        ) : <Empty>No fee structures yet. Clearance cannot be approved for a programme/term until an active structure applies.</Empty>}
      </Card>
      {creating && <CreateFs components={comps.data?.filter((c) => c.is_active) ?? []} programmes={progs.data ?? []} onClose={() => setCreating(false)} onDone={() => { setCreating(false); refresh(); }} />}
    </div>
  );
}

function CreateFs({ components, programmes, onClose, onDone }: { components: Comp[]; programmes: Named[]; onClose: () => void; onDone: () => void }) {
  const [f, setF] = useState({ programme_id: "", calendar_id: "", term_id: "", batch_id: "", effective_from: "", effective_to: "" });
  const [lines, setLines] = useState<{ component_id: string; amount: string }[]>([{ component_id: "", amount: "" }]);
  const cals = useQuery<Named[]>({ queryKey: ["sap", "admin", "calendars"], queryFn: async () => (await api.get("/sap/admin/lookups/calendars")).data });
  const batches = useQuery<Batch[]>({ queryKey: ["sap", "admin", "batches", f.programme_id], enabled: !!f.programme_id, queryFn: async () => (await api.get("/sap/admin/batches", { params: { programme_id: f.programme_id } })).data });
  const structs = useQuery<Structure[]>({ queryKey: ["sap", "admin", "structures", f.programme_id], enabled: !!f.programme_id, queryFn: async () => (await api.get("/sap/admin/programme-structures", { params: { programme_id: f.programme_id } })).data });
  const active = structs.data?.find((s) => s.status === "active");
  const terms = useQuery<Structure>({ queryKey: ["sap", "admin", "structure", active?.id], enabled: !!active, queryFn: async () => (await api.get(`/sap/admin/programme-structures/${active!.id}`)).data });
  const create = useMutation({
    mutationFn: async () => (await api.post("/sap/admin/fee-structures", { programme_id: f.programme_id, calendar_id: f.calendar_id, term_id: f.term_id, batch_id: f.batch_id || null, effective_from: f.effective_from || null, effective_to: f.effective_to || null, lines })).data,
    onSuccess: () => { toast.success("Draft fee structure created. Activate it when it is correct."); onDone(); }, onError: (e) => errToast(e, "Could not create the fee structure."),
  });
  const setLine = (i: number, patch: Partial<{ component_id: string; amount: string }>) => setLines(lines.map((l, j) => (j === i ? { ...l, ...patch } : l)));
  const valid = f.programme_id && f.calendar_id && f.term_id && lines.length > 0 && lines.every((l) => l.component_id && /^\d+(\.\d{1,2})?$/.test(l.amount.trim()));
  return (
    <Modal title="New fee structure" onClose={onClose} wide>
      <div className="grid md:grid-cols-2 gap-x-4">
        <Field label="Programme"><select className={inputCls} value={f.programme_id} onChange={(e) => setF({ ...f, programme_id: e.target.value, term_id: "", batch_id: "" })}><option value="">Select…</option>{programmes.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}</select></Field>
        <Field label="Academic year"><select className={inputCls} value={f.calendar_id} onChange={(e) => setF({ ...f, calendar_id: e.target.value })}><option value="">Select…</option>{cals.data?.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}</select></Field>
        <Field label="Semester (term)"><select className={inputCls} value={f.term_id} onChange={(e) => setF({ ...f, term_id: e.target.value })}><option value="">Select…</option>{terms.data?.terms?.map((t) => <option key={t.id} value={t.id}>{t.sequence_no}. {t.label}</option>)}</select></Field>
        <Field label="Batch (optional — beats the general structure)"><select className={inputCls} value={f.batch_id} onChange={(e) => setF({ ...f, batch_id: e.target.value })}><option value="">All batches</option>{batches.data?.map((b) => <option key={b.id} value={b.id}>{b.name}</option>)}</select></Field>
        <Field label="Effective from (optional)"><input type="date" className={inputCls} value={f.effective_from} onChange={(e) => setF({ ...f, effective_from: e.target.value })} /></Field>
        <Field label="Effective to (optional)"><input type="date" className={inputCls} value={f.effective_to} onChange={(e) => setF({ ...f, effective_to: e.target.value })} /></Field>
      </div>
      <h4 className="font-semibold mb-1">Lines</h4>
      {lines.map((l, i) => (
        <div key={i} className="flex gap-2 mb-2">
          <select className={inputCls} value={l.component_id} onChange={(e) => setLine(i, { component_id: e.target.value })}><option value="">Component…</option>{components.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}</select>
          <input className={`${inputCls} !w-40`} inputMode="decimal" placeholder="Amount" value={l.amount} onChange={(e) => setLine(i, { amount: e.target.value })} />
          <Btn tone="secondary" onClick={() => setLines(lines.filter((_, j) => j !== i))} disabled={lines.length === 1}>Remove</Btn>
        </div>
      ))}
      <Btn tone="secondary" onClick={() => setLines([...lines, { component_id: "", amount: "" }])}>Add line</Btn>
      <div className="flex justify-end gap-2 mt-4"><Btn tone="secondary" onClick={onClose}>Cancel</Btn><Btn onClick={() => create.mutate()} disabled={!valid || create.isPending}>Create draft</Btn></div>
    </Modal>
  );
}
