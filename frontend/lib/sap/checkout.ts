// SAP Phase 4 — sends the browser to the payment gateway. Pure DOM, no React, axios or AMS imports.
// The server decides HOW (a plain redirect or an auto-submitted form post carrying the gateway's own fields); the browser never builds amounts,
// signatures or order data, and nothing it submits is trusted: the payment's status is always read from the server afterwards.

export interface CheckoutInstruction {
  kind: string;
  url: string | null;
  method?: string | null;
  fields?: Record<string, string> | null;
}

/** True when the instruction needs an auto-submitted POST form (a gateway that takes its parameters by form post). */
export function isFormPost(c: CheckoutInstruction | null | undefined): boolean {
  return !!c && !!c.url && String(c.method ?? "GET").toUpperCase() === "POST";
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
