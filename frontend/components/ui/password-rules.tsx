"use client";
// Password rules shown live while typing (BUSINESS_LOGIC.md AU.6). The backend enforces the same rules, and also that
// the new password differs from the current one (it cannot be checked here without the current password).
import { CheckCircle2, Circle } from "lucide-react";

export function passwordChecks(pw: string, confirm: string) {
  return [
    { label: "At least 8 characters", ok: pw.length >= 8 },
    { label: "At least one letter", ok: /[A-Za-z]/.test(pw) },
    { label: "At least one number", ok: /\d/.test(pw) },
    { label: "Both passwords match", ok: pw.length > 0 && pw === confirm },
    { label: "Different from your temporary / current password", ok: null },   // checked by the server
  ];
}

export function passwordValid(pw: string, confirm: string): boolean {
  return passwordChecks(pw, confirm).every((c) => c.ok !== false);
}

export function PasswordRules({ password, confirm }: { password: string; confirm: string }) {
  return (
    <ul className="space-y-1 text-sm" aria-label="Password rules">
      {passwordChecks(password, confirm).map((c) => (
        <li key={c.label} className={`flex items-center gap-2 ${c.ok ? "text-green-700" : "text-gray-600"}`}>
          {c.ok ? <CheckCircle2 size={15} /> : <Circle size={15} />}{c.label}
        </li>
      ))}
    </ul>
  );
}
