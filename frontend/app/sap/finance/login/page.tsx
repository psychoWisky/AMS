import { redirect } from "next/navigation";

// Retired URL: there is one SAP login.
export default function SapFinanceLoginPage() {
  redirect("/sap/login");
}
