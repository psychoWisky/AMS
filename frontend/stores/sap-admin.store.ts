"use client";
import { createSapSessionStore } from "@/lib/sap/session-store";
import { SAP_STORAGE_KEYS } from "@/lib/sap/session-logic";

// SAP Administrator portal session (storage key `sap-admin-auth`). Separate from the AMS and SAP Student stores.
export const useSapAdminStore = createSapSessionStore("admin", SAP_STORAGE_KEYS.admin);
