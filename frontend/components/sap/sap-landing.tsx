"use client";
import { useQuery } from "@tanstack/react-query";
import Link from "next/link";
import { LayoutDashboard } from "lucide-react";
import { SAP_NAV, SAP_PATHS, type SapPortal } from "@/lib/sap/session-logic";
import { SAP_PORTALS } from "@/lib/sap/portals";
import { SAP_NAV_ICON } from "@/components/sap/sap-portal-shell";
import { fmtMoney } from "@/lib/sap/format";

// Dashboard of the SAP Administrator and SAP Student portals, laid out like the AMS dashboard: a welcome line, a profile card and one tile per sidebar item. It
// still calls the portal's own overview route (`/sap/{portal}/overview`), which only that portal's session can reach, so a session that is not valid for this
// portal never gets past it. The account actions (Change Password, Sign out) live in the top bar only. The Finance portal has its own dashboard with counts.
const TILE_COLORS = ["bg-blue-50 text-blue-700", "bg-teal-50 text-teal-700", "bg-purple-50 text-purple-700", "bg-orange-50 text-orange-700",
  "bg-green-50 text-green-700", "bg-indigo-50 text-indigo-700", "bg-amber-50 text-amber-700", "bg-red-50 text-red-700"];

const DESC: Record<string, string> = {
  "/sap/admin/structures": "Fee structures per programme and semester",
  "/sap/admin/batches": "Batches and their current semester",
  "/sap/admin/students": "Students, profiles and eligibility",
  "/sap/admin/windows": "Payment and admission windows",
  "/sap/admin/clearance": "Dues clearance cases",
  "/sap/admin/fees": "Fee obligations issued to students",
  "/sap/admin/payments": "Online and offline payments, reconciliation findings",
  "/sap/admin/admissions": "Confirm, reject, cancel or reopen semester admissions",
  "/sap/admin/finance-requests": "Requests sent to Finance & Accounts and their decisions",
  "/sap/admin/refunds": "Refund eligibility decisions and their progress",
  "/sap/admin/repeat-students": "Students who must repeat a semester and where they are placed",
  "/sap/admin/audit": "Who did what, and when",
  "/sap/admission": "Your semester admission and its steps",
  "/sap/payments": "Your payments and receipts",
};

interface Dash {
  batches: Record<string, number>; windows: Record<string, number>; clearances: { awaiting_review: number; returned_for_correction: number; approved: number; not_submitted: number };
  admissions: Record<string, number>; obligations: Record<string, number>; payments: Record<string, number>; payments_needing_attention: number;
  collected: Record<string, string>; refunded: Record<string, string>; open_findings: number; refunds: Record<string, number>; finance_requests_pending: number;
}
const money = (m: Record<string, string> | undefined) => (m && Object.keys(m).length ? Object.entries(m).map(([c, a]) => fmtMoney(a, c)).join(" + ") : fmtMoney("0", "INR"));

// Figures for the SAP Administrator's home page (`GET /sap/admin/dashboard`, read-only). Each stat links to the page where it is acted on.
function Stats({ title, items }: { title: string; items: { label: string; value: string | number | undefined; href: string; tone?: string; testid: string }[] }) {
  return (
    <div className="bg-white rounded-2xl border border-gray-200 p-5 mb-6">
      <h2 className="font-bold text-gray-800 mb-3">{title}</h2>
      <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
        {items.map((i) => (
          <Link key={i.label} href={i.href} data-testid={i.testid} className="rounded-xl border border-gray-200 px-3 py-2.5 hover:border-[#0D6E6E] hover:shadow-sm">
            <p className="text-sm text-gray-600">{i.label}</p>
            <p className={`text-2xl font-bold ${i.tone ?? "text-gray-900"}`}>{i.value ?? "—"}</p>
          </Link>
        ))}
      </div>
    </div>
  );
}

function AdminStats() {
  const { api } = SAP_PORTALS.admin;
  const { data: d } = useQuery({ queryKey: ["sap", "admin", "dashboard"], queryFn: async () => (await api.get("/sap/admin/dashboard")).data as Dash });
  return (
    <>
      <Stats title="Batches, windows and admissions" items={[
        { label: "Active batches", value: d?.batches.active ?? (d ? 0 : undefined), href: "/sap/admin/batches", tone: "text-teal-700", testid: "stat-active-batches" },
        { label: "Open admission windows", value: d?.windows.open ?? (d ? 0 : undefined), href: "/sap/admin/windows", tone: "text-blue-700", testid: "stat-open-windows" },
        { label: "Clearances awaiting review", value: d?.clearances.awaiting_review, href: "/sap/admin/clearance", tone: "text-amber-700", testid: "stat-clearances-due" },
        { label: "Admissions awaiting confirmation", value: d?.admissions.awaiting_confirmation ?? (d ? 0 : undefined), href: "/sap/admin/admissions", tone: "text-purple-700", testid: "stat-admissions-awaiting" },
      ]} />
      <Stats title="Payments" items={[
        { label: "Needing your attention", value: d?.payments_needing_attention, href: "/sap/admin/payments", tone: "text-amber-700", testid: "stat-payments-attention" },
        { label: "Confirmed payments", value: d?.payments.confirmed ?? (d ? 0 : undefined), href: "/sap/admin/payments", tone: "text-green-700", testid: "stat-payments-confirmed" },
        { label: "Collected (confirmed)", value: d ? money(d.collected) : undefined, href: "/sap/admin/payments", tone: "text-green-700", testid: "stat-collected" },
        { label: "Refunded", value: d ? money(d.refunded) : undefined, href: "/sap/admin/refunds", tone: "text-red-700", testid: "stat-refunded" },
        { label: "Fees issued, unpaid", value: d?.obligations.issued ?? (d ? 0 : undefined), href: "/sap/admin/fees", testid: "stat-fees-unpaid" },
        { label: "Refunds waiting for Finance", value: d?.refunds.eligible ?? (d ? 0 : undefined), href: "/sap/admin/refunds", tone: "text-orange-700", testid: "stat-refunds-waiting" },
        { label: "Finance requests pending", value: d?.finance_requests_pending, href: "/sap/admin/finance-requests", tone: "text-indigo-700", testid: "stat-finance-pending" },
        { label: "Open reconciliation findings", value: d?.open_findings, href: "/sap/admin/payments", tone: "text-red-700", testid: "stat-findings" },
      ]} />
    </>
  );
}

export function SapLanding({ portal }: { portal: SapPortal }) {
  const { api, title, store } = SAP_PORTALS[portal];
  const user = store((s) => s.user);
  const { data, isError, isLoading } = useQuery({
    queryKey: ["sap", portal, "overview"],
    queryFn: async () => (await api.get(`/sap/${portal}/overview`)).data as { full_name: string; repeat_placement?: { status: string; repeat_term: string | null; target_batch: string | null; window: { id: string; status: string; name: string } | null } | null },
  });
  const tiles = SAP_NAV[portal].filter((n) => n.href !== SAP_PATHS[portal].home);
  const name = data?.full_name ?? user?.full_name;
  return (
    <div className="max-w-6xl mx-auto">
      <div className="mb-8">
        <h1 className="text-3xl font-bold text-gray-900">Welcome back{name ? `, ${name}` : ""}!</h1>
        <p className="text-gray-700 mt-1">{title} · AVFU Semester Admission &amp; Payment</p>
      </div>
      {isError && <p className="mb-4 text-red-700">Your session could not be verified.</p>}
      {portal === "student" && data?.repeat_placement && (
        <div data-testid="repeat-banner" className="mb-6 rounded-2xl border border-amber-300 bg-amber-50 p-4 text-sm text-amber-900">
          <p className="font-semibold">You have been placed to repeat a semester{data.repeat_placement.repeat_term ? ` (${data.repeat_placement.repeat_term})` : ""}{data.repeat_placement.target_batch ? ` with batch ${data.repeat_placement.target_batch}` : ""}.</p>
          {data.repeat_placement.window?.status === "open"
            ? <p className="mt-1">Admission is open. <Link href="/sap/admission" className="underline font-semibold">Go to Admission</Link> to apply.</p>
            : <p className="mt-1">Admission is not open for you yet. Please wait for the university to open the admission window.</p>}
        </div>
      )}
      <div className="mb-6 bg-white rounded-2xl border border-gray-200 p-5">
        <h2 className="font-bold text-gray-800 mb-3">Your Profile</h2>
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-4 text-sm">
          <div><p className="text-gray-700">Name</p><p className="font-semibold">{isLoading ? "…" : name ?? "—"}</p></div>
          <div><p className="text-gray-700">Role</p><p className="font-semibold">{title}</p></div>
          <div><p className="text-gray-700">Email</p><p className="font-semibold break-all">{user?.email ?? "—"}</p></div>
        </div>
      </div>
      {portal === "admin" && <AdminStats />}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
        {tiles.map((item, i) => {
          const Icon = SAP_NAV_ICON[item.label] ?? LayoutDashboard;
          return (
            <Link key={item.href} href={item.href} className="bg-white rounded-2xl border border-gray-200 p-5 hover:shadow-md transition-all group hover:border-[#0D6E6E]">
              <div className={`w-12 h-12 rounded-xl flex items-center justify-center mb-4 ${TILE_COLORS[i % TILE_COLORS.length]}`}><Icon size={22} aria-hidden="true" /></div>
              <h3 className="font-bold text-gray-900 group-hover:text-[#0D6E6E] transition-colors">{item.label}</h3>
              {DESC[item.href] && <p className="text-sm text-gray-700 mt-1">{DESC[item.href]}</p>}
            </Link>
          );
        })}
      </div>
    </div>
  );
}
