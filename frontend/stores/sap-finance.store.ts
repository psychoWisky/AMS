"use client";
import { createSapSessionStore } from "@/lib/sap/session-store";
import { SAP_STORAGE_KEYS } from "@/lib/sap/session-logic";

// SAP Finance & Accounts portal session (storage key `sap-finance-auth`). Separate from the AMS, SAP Administrator and SAP Student stores.
export const useSapFinanceStore = createSapSessionStore("finance", SAP_STORAGE_KEYS.finance);
