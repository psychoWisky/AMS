import { SapPortalShell } from "@/components/sap/sap-portal-shell";

// SAP Student portal (authenticated area): /sap and /sap/change-password. The login page (/sap/login) sits outside this group.
export default function SapStudentLayout({ children }: { children: React.ReactNode }) {
  return <SapPortalShell portal="student">{children}</SapPortalShell>;
}
