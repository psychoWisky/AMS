"use client";
import { useState } from "react";
import { Loader2 } from "lucide-react";

// A button for an async action (opening a PDF, a download…): disabled with a spinner while it runs, so the user can see something is happening.
export function AsyncButton({ onClick, children, className = "" }: { onClick: () => Promise<unknown> | void; children: React.ReactNode; className?: string }) {
  const [busy, setBusy] = useState(false);
  return (
    <button type="button" disabled={busy} aria-busy={busy} className={className}
      onClick={async () => { setBusy(true); try { await onClick(); } finally { setBusy(false); } }}>
      <span className="inline-flex items-center gap-1.5">{busy && <Loader2 size={12} className="animate-spin" />}{children}</span>
    </button>
  );
}
