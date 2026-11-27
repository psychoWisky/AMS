import { SapPortalShell } from "@/components/sap/sap-portal-shell";

// SAP Finance & Accounts portal (authenticated area): /sap/finance/** . /sap/finance/login sits outside this group.
export default function SapFinanceLayout({ children }: { children: React.ReactNode }) {
  return <SapPortalShell portal="finance">{children}</SapPortalShell>;
}
