// SAP Phase 4 — sends the browser to the payment gateway. Pure DOM, no React, axios or AMS imports.
// The server decides HOW (a plain redirect, an auto-submitted form post, or the BillDesk ACE SDK) and supplies every gateway value; the browser never
// builds amounts, signatures or order data, and nothing it submits is trusted: the payment's status is always read from the server afterwards.

export interface CheckoutInstruction {
  kind: string;
  url: string | null;
  method?: string | null;
  fields?: Record<string, string> | null;
}

/** The BillDesk ACE SDK entry point (docs.billdesk.io/docs/ace-sdk, Step 4). */
export interface BillDeskSdkConfig {
  flowConfig: { merchantId: string; bdOrderId: string; authToken: string; childWindow: boolean; returnUrl: string };
  flowType: "payments";
}
declare global {
  interface Window {
    loadBillDeskSdk?: (config: BillDeskSdkConfig) => void;
  }
}

/** The checkout could not be opened (SDK blocked, not loaded, or the instruction is unusable). No payment is affected: the server still owns the status. */
export class CheckoutLaunchError extends Error {}

const ACE_HOSTS = new Set(["uat1.billdesk.com", "pay.billdesk.com"]);   // where the SDK script may come from
let sdkLoad: Promise<void> | null = null;                                // one script element per page, ever
let failedLoads = 0;                                                     // a browser never re-fetches a module URL that failed: a retry adds ?retry=N (BillDesk ignores it)
let launching = false;                                                   // a second click while one launch is in progress is ignored

/** True when the instruction needs an auto-submitted POST form (a gateway that takes its parameters by form post). */
export function isFormPost(c: CheckoutInstruction | null | undefined): boolean {
  return !!c && !!c.url && String(c.method ?? "GET").toUpperCase() === "POST";
}

function loadSdk(url: string): Promise<void> {
  if (window.loadBillDeskSdk) return Promise.resolve();
  if (!sdkLoad) {
    sdkLoad = new Promise<void>((resolve, reject) => {
      const s = document.createElement("script");
      s.type = "module";
      s.src = failedLoads ? `${url}?retry=${failedLoads}` : url;
      const fail = (msg: string) => { s.remove(); sdkLoad = null; failedLoads += 1; reject(new CheckoutLaunchError(msg)); };   // a later click may retry
      s.onload = () => (window.loadBillDeskSdk ? resolve() : fail("The payment window did not start."));
      s.onerror = () => fail("The payment window could not be loaded.");
      document.head.appendChild(s);
    });
  }
  return sdkLoad;
}

/** Opens the BillDesk ACE checkout on this page. Resolves once the SDK has been started; rejects with CheckoutLaunchError (never marks anything failed).
 *  The auth token lives only in this call's arguments: it is not stored, logged or kept after the SDK has taken it. */
export async function launchAce(c: CheckoutInstruction): Promise<void> {
  const f = c.fields ?? {};
  let host = "";
  try { const u = new URL(c.url ?? ""); host = u.protocol === "https:" ? u.hostname : ""; } catch { /* host stays empty */ }
  if (!ACE_HOSTS.has(host) || !f.merchantId || !f.bdOrderId || !f.authToken || !f.returnUrl) throw new CheckoutLaunchError("Invalid checkout instruction.");
  if (launching) return;
  launching = true;
  try {
    await loadSdk(c.url as string);
    window.loadBillDeskSdk!({ flowConfig: { merchantId: f.merchantId, bdOrderId: f.bdOrderId, authToken: f.authToken, childWindow: true, returnUrl: f.returnUrl }, flowType: "payments" });
  } finally {
    setTimeout(() => { launching = false; }, 2000);                      // the SDK opens its own modal; this only absorbs double clicks
  }
}

/** Redirect (GET) or submit a hidden POST form to the gateway's URL. Only http(s) URLs are ever used. */
export function launchCheckout(c: CheckoutInstruction): void {
  if (!c.url || !/^https?:\/\//i.test(c.url)) throw new Error("Invalid checkout address.");
  if (!isFormPost(c)) {
    window.location.assign(c.url);
    return;
  }
  const form = document.createElement("form");
  form.method = "POST";
  form.action = c.url;
  form.style.display = "none";
  for (const [name, value] of Object.entries(c.fields ?? {})) {
    const input = document.createElement("input");
    input.type = "hidden";
    input.name = name;
    input.value = value;
    form.appendChild(input);
  }
  document.body.appendChild(form);
  form.submit();
}
