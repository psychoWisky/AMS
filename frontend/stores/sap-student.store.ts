"use client";
import { createSapSessionStore } from "@/lib/sap/session-store";
import { SAP_STORAGE_KEYS } from "@/lib/sap/session-logic";

// SAP Student portal session (storage key `sap-student-auth`). Separate from the AMS and SAP Administrator stores.
export const useSapStudentStore = createSapSessionStore("student", SAP_STORAGE_KEYS.student);
