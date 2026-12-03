import { redirect } from "next/navigation";

// Retired URL: there is one SAP login.
export default function SapAdminLoginPage() {
  redirect("/sap/login");
}
