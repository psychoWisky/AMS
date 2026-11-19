import { SapPortalShell } from "@/components/sap/sap-portal-shell";

// SAP Administrator portal (authenticated area): /sap/admin and /sap/admin/change-password. /sap/admin/login sits outside this group.
export default function SapAdminLayout({ children }: { children: React.ReactNode }) {
  return <SapPortalShell portal="admin">{children}</SapPortalShell>;
}
