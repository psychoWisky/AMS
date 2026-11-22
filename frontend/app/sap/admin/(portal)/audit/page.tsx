"use client";
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { fmtDate } from "@/lib/sap/format";
import { Btn, Card, Empty, Field, inputCls, Table, td } from "@/components/sap/ui";

// SAP Administrator — audit trail of every SAP administrative and financial action (read-only).
const { api } = SAP_PORTALS.admin;
interface Item { id: string; action: string; entity_type: string | null; entity_id: string | null; user_id: string | null; role_context: string | null; new_value: unknown; metadata: unknown; created_at: string }

export default function AuditPage() {
  const [action, setAction] = useState("");
  const [entityType, setEntityType] = useState("");
  const [page, setPage] = useState(0);
  const size = 50;
  const q = useQuery<{ total: number; items: Item[] }>({
    queryKey: ["sap", "admin", "audit", action, entityType, page],
    queryFn: async () => (await api.get("/sap/admin/audit", { params: { action: action || undefined, entity_type: entityType || undefined, limit: size, offset: page * size } })).data,
  });
  return (
    <div className="max-w-6xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Audit trail</h1>
      <Card title="SAP actions">
        <div className="grid md:grid-cols-2 gap-x-4">
          <Field label="Action (exact, e.g. sap.payment.confirm)"><input className={inputCls} value={action} onChange={(e) => { setAction(e.target.value); setPage(0); }} /></Field>
          <Field label="Entity type (e.g. admission, payment)"><input className={inputCls} value={entityType} onChange={(e) => { setEntityType(e.target.value); setPage(0); }} /></Field>
        </div>
        {q.data?.items.length ? (
          <Table head={["When", "Action", "Entity", "By", "Details"]}>
            {q.data.items.map((i) => (
              <tr key={i.id} className="border-b border-gray-100"><td className={td}>{fmtDate(i.created_at)}</td><td className={td}>{i.action}</td><td className={`${td} text-xs`}>{i.entity_type}<div>{i.entity_id?.slice(0, 13)}</div></td>
                <td className={`${td} text-xs`}>{i.role_context ?? "—"}{i.user_id ? <div>{i.user_id.slice(0, 8)}…</div> : null}</td>
                <td className={`${td} text-xs max-w-md break-words`}>{JSON.stringify({ ...(i.new_value as object | null), ...(i.metadata as object | null) }).slice(0, 220)}</td></tr>
            ))}
          </Table>
        ) : <Empty>{q.isLoading ? "Loading…" : "No entries."}</Empty>}
        <div className="flex items-center gap-2 mt-3"><Btn tone="secondary" onClick={() => setPage((p) => Math.max(0, p - 1))} disabled={page === 0}>Previous</Btn><span className="text-sm text-gray-600">Page {page + 1} of {Math.max(1, Math.ceil((q.data?.total ?? 0) / size))}</span><Btn tone="secondary" onClick={() => setPage((p) => p + 1)} disabled={(page + 1) * size >= (q.data?.total ?? 0)}>Next</Btn></div>
      </Card>
    </div>
  );
}
