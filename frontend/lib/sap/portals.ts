import { sapAdminApi, sapFinanceApi, sapStudentApi } from "@/services/sap-api";
import { useSapAdminStore } from "@/stores/sap-admin.store";
import { useSapFinanceStore } from "@/stores/sap-finance.store";
import { useSapStudentStore } from "@/stores/sap-student.store";

// Portal -> its own store and its own API client. The only place the three are paired.
export const SAP_PORTALS = {
  admin: { store: useSapAdminStore, api: sapAdminApi, title: "SAP Administrator" },
  student: { store: useSapStudentStore, api: sapStudentApi, title: "SAP Student" },
  finance: { store: useSapFinanceStore, api: sapFinanceApi, title: "Finance & Accounts" },
} as const;
