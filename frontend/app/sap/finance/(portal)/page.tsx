"use client";
import Link from "next/link";
import { useQuery } from "@tanstack/react-query";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { Card, Empty } from "@/components/sap/ui";

// SAP Finance & Accounts — dashboard. Counts only; every decision is taken on the Requests / Refunds pages. The backend authorizes each call.
const { api } = SAP_PORTALS.finance;

interface Overview { refunds_by_status: Record<string, number>; pending_requests: Record<string, number>; unknown_refunds: number; awaiting_initiation: number }

export default function FinanceHome() {
  const { data, isLoading, isError } = useQuery({ queryKey: ["sap", "finance", "overview"], queryFn: async () => (await api.get("/sap/finance/overview")).data as Overview });
  const pending = data ? Object.values(data.pending_requests).reduce((a, b) => a + b, 0) : 0;
  return (
    <div className="max-w-4xl mx-auto">
      <h1 className="text-2xl font-bold mb-4">Finance &amp; Accounts</h1>
      {isLoading && <Empty>Loading…</Empty>}
      {isError && <p className="text-red-700">Your session could not be verified.</p>}
      {data && (
        <>
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 mb-5">
            <Link href="/sap/finance/requests" className="bg-white rounded-2xl shadow p-5 block hover:ring-2 hover:ring-[#0D6E6E]">
              <p className="text-3xl font-bold">{pending}</p><p className="text-sm text-gray-600">Requests awaiting your decision</p>
              <p className="text-xs text-gray-500 mt-1">Reopening clearance: {data.pending_requests.reopen_clearance ?? 0} · Expiry confirmation: {data.pending_requests.expiry_confirmation ?? 0}</p>
            </Link>
            <Link href="/sap/finance/refunds" className="bg-white rounded-2xl shadow p-5 block hover:ring-2 hover:ring-[#0D6E6E]">
              <p className="text-3xl font-bold">{data.awaiting_initiation}</p><p className="text-sm text-gray-600">Refunds awaiting initiation</p>
            </Link>
            <Link href="/sap/finance/refunds" className="bg-white rounded-2xl shadow p-5 block hover:ring-2 hover:ring-[#0D6E6E]">
              <p className="text-3xl font-bold">{data.unknown_refunds}</p><p className="text-sm text-gray-600">Refunds with an unknown or in-flight outcome</p>
            </Link>
          </div>
          <Card title="Refunds by status">
            {Object.keys(data.refunds_by_status).length === 0 ? <Empty>No refunds yet.</Empty> : (
              <ul className="text-sm text-gray-800 grid grid-cols-2 sm:grid-cols-3 gap-2">
                {Object.entries(data.refunds_by_status).map(([s, n]) => <li key={s}><span className="font-semibold">{n}</span> {s.replace(/_/g, " ")}</li>)}
              </ul>
            )}
          </Card>
        </>
      )}
      <Link href="/sap/finance/change-password" className="inline-block mt-2 text-sm text-[#0D6E6E] underline">Change password</Link>
    </div>
  );
}
