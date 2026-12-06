#!/usr/bin/env node
// SAP Phase 2 — frontend checks for the clearance / payment / admission UI (plain Node script; `npm run check:sap-phase2-ui`).
//   Part 1 EXECUTES the pure helpers (lib/sap/format.ts): status vocabularies, money, remarks, the gateway-return URL parser, term layout.
//   Part 2 asserts, on the source of EVERY file under app/sap, components/sap and lib/sap, that the portals stay isolated from AMS and from
//          each other, that no status is ever taken from the browser/URL, that each action calls the right endpoint, that mandatory-remark
//          actions enforce the remark, and that there are no placeholder controls.
// The frontend is UX only: the backend authorizes and decides everything (tests/test_sap_*.py).
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (...p) => fs.readFileSync(path.join(root, ...p), "utf8");
const exists = (...p) => fs.existsSync(path.join(root, ...p));
const strip = (s) => s.replace(/\/\*[\s\S]*?\*\//g, "").replace(/(^|[^:])\/\/.*$/gm, "$1");
let n = 0;
const ok = (m) => { n += 1; console.log(`  ok - ${m}`); };

function walk(dir) {
  const out = [];
  for (const e of fs.readdirSync(path.join(root, dir), { withFileTypes: true })) {
    const rel = path.join(dir, e.name);
    if (e.isDirectory()) out.push(...walk(rel));
    else if (/\.(tsx?|mjs)$/.test(e.name)) out.push(rel);
  }
  return out;
}

// ── Part 1: behaviour ──────────────────────────────────────────────────────────────────────────────────────────────────
const F = await import(pathToFileURL(path.join(root, "lib", "sap", "format.ts")).href);

{ // every backend status has a label and a tone
  const pay = ["created", "initiated", "pending", "gateway_verified", "awaiting_evidence", "awaiting_offline_review", "confirmed", "rejected", "failed", "cancelled", "expired", "needs_review"];
  const adm = ["applied", "clearance_approved", "awaiting_confirmation", "completed", "rejected", "cancelled", "needs_review"];
  const clr = ["not_submitted", "submitted", "resubmitted", "returned_for_correction", "approved"];
  for (const s of pay) assert.ok(F.PAYMENT_STATUS_LABEL[s], `payment status ${s} has a label`);
  for (const s of adm) assert.ok(F.ADMISSION_STATUS_LABEL[s], `admission status ${s} has a label`);
  for (const s of clr) assert.ok(F.CLEARANCE_STATUS_LABEL[s], `clearance status ${s} has a label`);
  assert.ok(F.PAYMENT_STATUS_LABEL.returned_for_correction && F.PAYMENT_STATUS_LABEL.verified_awaiting_confirmation, "student-facing display statuses exist");
  assert.equal(F.toneOf("confirmed"), "green"); assert.equal(F.toneOf("failed"), "red"); assert.equal(F.toneOf("returned_for_correction"), "amber"); assert.equal(F.toneOf("zzz"), "gray");
  assert.notEqual(F.PAYMENT_STATUS_LABEL.gateway_verified, F.PAYMENT_STATUS_LABEL.confirmed, "a gateway-verified payment is never presented as confirmed");
  assert.ok(/awaiting/i.test(F.PAYMENT_STATUS_LABEL.gateway_verified), "a verified payment is labelled as awaiting administrator confirmation");
  assert.ok(!/fail/i.test(F.PAYMENT_STATUS_LABEL.returned_for_correction), "a returned proof is not described as a failure");
  assert.equal(F.label(F.PAYMENT_STATUS_LABEL, null), "—"); assert.equal(F.label({}, "some_status"), "some status");
  ok("every payment/admission/clearance status has a label; verified != confirmed; returned proof is not a failure");
}

{ // money, remarks, return-URL parsing, idempotency, layout
  assert.equal(F.fmtMoney("12000.00"), "₹12,000.00"); assert.equal(F.fmtMoney("1234567.5"), "₹12,34,567.50"); assert.equal(F.fmtMoney(null), "—"); assert.equal(F.fmtMoney("abc"), "abc");
  assert.equal(F.fmtMoney("5", "USD"), "USD 5.00");
  assert.equal(F.remarkOk("  needs fixing "), true); for (const bad of ["", "   ", "\n\t", null, undefined]) assert.equal(F.remarkOk(bad), false, String(bad));
  assert.equal(F.refFromSearch("ref=SIM-abc123"), "SIM-abc123");
  assert.equal(F.refFromSearch("status=success&paid=true"), null, "a URL with only a success flag yields no reference");
  assert.equal(F.refFromSearch("ref=SIM-abc&status=success&amount=1"), "SIM-abc", "only the reference is read");
  for (const evil of ["ref=<script>", "ref=a b", "ref=../../x", `ref=${"a".repeat(65)}`, "ref="]) assert.equal(F.refFromSearch(evil), null, evil);
  const k1 = F.newIdempotencyKey(), k2 = F.newIdempotencyKey();
  assert.notEqual(k1, k2); assert.match(k1, /^[A-Za-z0-9_.:-]{8,100}$/);
  assert.deepEqual(F.layoutTerms(4, 2), [{ sequence_no: 1, year_no: 1, term_in_year: 1 }, { sequence_no: 2, year_no: 1, term_in_year: 2 }, { sequence_no: 3, year_no: 2, term_in_year: 1 }, { sequence_no: 4, year_no: 2, term_in_year: 2 }]);
  assert.deepEqual(F.layoutTerms(3, 3).map((t) => t.year_no), [1, 1, 1]); assert.deepEqual(F.layoutTerms(0, 2), []);
  ok("money formatting, mandatory-remark rule, gateway-return URL parsing (only the reference), idempotency keys, term layout");
}

// ── Part 2: source assertions ──────────────────────────────────────────────────────────────────────────────────────────
const files = [...walk("app/sap"), ...walk("components/sap"), ...walk("lib/sap"), path.join("services", "sap-api.ts"), path.join("stores", "sap-admin.store.ts"), path.join("stores", "sap-student.store.ts")];
const src = Object.fromEntries(files.map((f) => [f.split(path.sep).join("/"), read(f)]));

{ // isolation from AMS
  assert.ok(files.length > 30, `expected the Phase 2 pages to exist (found ${files.length} SAP files)`);
  for (const [name, s] of Object.entries(src)) {
    const c = strip(s);
    assert.ok(!/from\s+["']@\/services\/api["']/.test(c), `${name} imports the AMS axios client`);
    assert.ok(!/from\s+["']@\/stores\/auth\.store["']/.test(c), `${name} imports the AMS auth store`);
    assert.ok(!/ams-auth/.test(c), `${name} touches the ams-auth key`);
    assert.ok(!/from\s+["']@\/components\/(layouts|ui)\//.test(c), `${name} imports an AMS component`);
    assert.ok(!/["'`]\/(auth|students|results|courses|enrollment|grading)\b/.test(c.replace(/["'`]\/sap\//g, "")), `${name} calls an AMS endpoint`);
  }
  ok(`${files.length} SAP files: none imports the AMS client, store or components, or calls an AMS endpoint`);
}

{ // portals do not cross
  for (const [name, s] of Object.entries(src)) {
    const c = strip(s);
    if (name.startsWith("app/sap/admin/")) { assert.ok(!/SAP_PORTALS\.student|sapStudentApi|useSapStudentStore/.test(c), `${name}: an admin page must not use the student client/store`); }
    if (name.startsWith("app/sap/(student)/")) { assert.ok(!/SAP_PORTALS\.admin|sapAdminApi|useSapAdminStore/.test(c), `${name}: a student page must not use the admin client/store`); }
    if (name.startsWith("app/sap/admin/") && /\/\(portal\)\//.test(name) && !/layout|change-password|login/.test(name)) assert.ok(/SAP_PORTALS\.admin/.test(c) || /SapLanding/.test(c), `${name} uses the admin portal client`);
    if (name.startsWith("app/sap/(student)/") && !/layout|change-password/.test(name)) assert.ok(/SAP_PORTALS\.student/.test(c) || /SapLanding/.test(c), `${name} uses the student portal client`);
    if (name.startsWith("app/sap/admin/")) assert.ok(!/["'`]\/sap\/student\//.test(c), `${name} must not call student endpoints`);
    if (name.startsWith("app/sap/(student)/")) assert.ok(!/["'`]\/sap\/admin\//.test(c), `${name} must not call admin endpoints`);
  }
  ok("admin pages use only the admin client and /sap/admin/**; student pages only the student client and /sap/student/**");
}

{ // route tree
  for (const p of [
    "app/sap/admin/(portal)/structures", "app/sap/admin/(portal)/batches", "app/sap/admin/(portal)/students", "app/sap/admin/(portal)/windows", "app/sap/admin/(portal)/clearance",
    "app/sap/admin/(portal)/fees", "app/sap/admin/(portal)/payments", "app/sap/admin/(portal)/admissions", "app/sap/admin/(portal)/audit",
    "app/sap/(student)/admission", "app/sap/(student)/admission/[id]", "app/sap/(student)/payments", "app/sap/(student)/payments/return", "app/sap/(student)/payments/simulator",
  ]) assert.ok(exists(...p.split("/"), "page.tsx"), `missing ${p}/page.tsx`);
  assert.ok(/SAP_NAV/.test(src["components/sap/sap-portal-shell.tsx"]), "the shell renders the portal navigation");
  const nav = src["lib/sap/session-logic.ts"];
  for (const h of ["/sap/admin/structures", "/sap/admin/payments", "/sap/admin/admissions", "/sap/admission", "/sap/payments"]) assert.ok(nav.includes(h), `navigation links to ${h}`);
  ok("all admin and student pages exist, are linked from the portal navigation, and live outside the AMS (app) group");
}

{ // payment return page: nothing trusted from the URL
  const r = strip(src["app/sap/(student)/payments/return/page.tsx"]);
  assert.ok(/refFromSearch\(/.test(r), "the return page parses the URL only through refFromSearch");
  assert.ok(!/searchParams?\.get\(\s*["'](status|paid|success|result|txn|amount|state)/i.test(r) && !/params\.get\(/.test(r), "no payment outcome is read from the URL");
  assert.ok(/\/sap\/student\/payments\/by-ref\//.test(r), "status comes from the SAP server");
  assert.ok(!/setStatus|useState<.*status/i.test(r), "no client-held payment status");
  assert.ok(/gateway_verified/.test(r) && /administrator confirms/.test(r), "a verified payment is explained as awaiting confirmation");
  assert.ok(/Suspense/.test(r), "useSearchParams sits under Suspense");
  const sim = strip(src["app/sap/(student)/payments/simulator/page.tsx"]);
  assert.ok(/\/sap\/student\/dev\/simulator\//.test(sim) && /status === 404/.test(sim), "the simulator page uses the dev endpoint and degrades when it is absent");
  assert.ok(!/localStorage|sessionStorage/.test(r + sim), "no payment state is persisted in the browser");
  ok("payment return page trusts only the reference; status is read from the server; the simulator page exists only as a dev client");
}

{ // student payment/clearance actions
  const d = strip(src["app/sap/(student)/admission/[id]/page.tsx"]);
  assert.ok(/Idempotency-Key/.test(d) && /newIdempotencyKey/.test(d), "payments are started with an Idempotency-Key");
  assert.ok(/payments\/online/.test(d) && /payments\/offline/.test(d) && /\/evidence/.test(d) && /\/clearance`/.test(d) && /clearance-template/.test(d), "online, offline, evidence, clearance upload and template download call their endpoints");
  assert.ok(/obligation\.payable|obligation!?\.payable/.test(d), "payment buttons are gated by the server's `payable` flag");
  assert.ok(/can_upload/.test(d), "clearance upload is gated by the server's `can_upload` flag");
  assert.ok(/latest_remark/.test(d) && /Correction requested/.test(d), "returned-for-correction remarks are shown for clearance and for payment proof");
  assert.ok(/offline-instructions/.test(d) || /instructions/.test(d), "offline instructions come from the server");
  assert.ok(/MULTIPART/.test(d) && (d.match(/MULTIPART/g) || []).length >= 3, "uploads declare multipart");
  assert.ok(!/amount\s*:\s*[^,}]*(input|state|value)/i.test(d), "the student never supplies an amount");
  assert.ok(!/setStatus|status\s*=\s*["']confirmed|"confirmed"\s*\)/.test(d.replace(/includes\(p\.status\)/g, "")), "the student page never sets a status");
  assert.ok(!/\/confirm|offline-review|\/approve|\/reopen/.test(d), "no administrative endpoint is reachable from the student page");
  ok("student admission page: idempotent payment start, server-gated actions, remarks shown, multipart uploads, no admin or amount control");
}

{ // admin actions and mandatory remarks
  const pay = strip(src["app/sap/admin/(portal)/payments/page.tsx"]);
  assert.ok(/\/payments\/\$\{id\}\/confirm/.test(pay) && /offline-review/.test(pay) && /reverify/.test(pay) && /resolve-review/.test(pay), "payment page: confirm, offline verify-and-confirm, reverify, resolve");
  assert.ok(/verified_against_records/.test(pay) && /attest/.test(pay), "offline confirmation requires the attestation checkbox");
  assert.ok(/disabled=\{!attest/.test(pay), "the confirm button is disabled until attested");
  assert.ok(/decision: "confirm"/.test(pay) && /decision: "return"/.test(pay) && /decision: "reject"/.test(pay), "offline: confirm / return / reject");
  assert.ok(/RemarkDialog[^>]*Return proof/.test(pay) && /RemarkDialog[^>]*Reject payment evidence/.test(pay), "return and reject ask for a remark");
  assert.ok(/gateway_verified/.test(pay) && /Confirm payment/.test(pay), "online: the confirmation queue and the separate confirm action");
  const cl = strip(src["app/sap/admin/(portal)/clearance/page.tsx"]);
  assert.ok(/\/sap\/admin\/clearance\/\$\{id\}\/\$\{verb\}/.test(cl) && /"approve" \| "return" \| "reopen"/.test(cl) && /clearance-templates/.test(cl), "clearance page: approve, return, reopen, templates");
  assert.ok(/RemarkDialog[^>]*Return for correction/.test(cl) && /RemarkDialog[^>]*Reopen approved clearance/.test(cl), "return and reopen ask for a remark");
  assert.ok(/status === "approved"/.test(cl) && /Reopen approved clearance/.test(cl), "reopen is offered only for an approved clearance");
  const ui = strip(src["components/sap/ui.tsx"]);
  assert.ok(/trim\(\)\.length > 0/.test(ui) && /disabled=\{!valid/.test(ui), "RemarkDialog blocks an empty/whitespace remark (the server enforces it too)");
  const ad = strip(src["app/sap/admin/(portal)/admissions/page.tsx"]);
  assert.ok(/\/payments\/\$\{id\}\/close/.test(pay) && /close-expire/.test(pay) && /close-cancel/.test(pay), "payment page: administrator expire/cancel with a mandatory remark dialog");
  const stu = read("app/sap/(student)/admission/[id]/page.tsx");
  assert.ok(/can_cancel/.test(stu) && /expires_at/.test(stu) && /expired/.test(stu), "student page: cancel only when the server says so, deadline and expiry/review notices shown");
  assert.ok(/\/admissions\/\$\{id\}\/confirm/.test(ad) && /reject/.test(ad) && /cancel/.test(ad), "admissions page: confirm, reject, cancel");
  assert.ok(/awaiting_confirmation/.test(ad) && /useState<string>\("awaiting_confirmation"\)/.test(ad), "the default queue is paid admissions awaiting confirmation");
  assert.ok(/never reverses the payment/.test(ad), "the page states that rejection never reverses a confirmed payment");
  const st = strip(src["app/sap/admin/(portal)/students/page.tsx"]);
  assert.ok(/assignments\/preview/.test(st) && /assignments\/confirm/.test(st) && /progression\/correct/.test(st) && /batch-corrections/.test(st), "students page: preview -> confirm assignment, progression correction, batch-correction request");
  const bt = strip(src["app/sap/admin/(portal)/batches/page.tsx"]);
  assert.ok(/requested_by !== me\.data\?\.id/.test(bt), "the requester is not offered the approve button (two-person rule; the server enforces it)");
  const w = strip(src["app/sap/admin/(portal)/windows/page.tsx"]);
  assert.ok(/\/open|"open"/.test(w) && /\/close|"close"/.test(w) && /eligibility/.test(w) && /candidates/.test(w), "windows page: open, close, candidates, eligibility");
  ok("admin pages call the right endpoints; remarks and attestation are enforced in the UI; two-person and confirmation rules are reflected");
}

{ // Phase 3: payment reconciliation, duplicate-payment review, reopening - helpers and wiring
  const fmt = await import(pathToFileURL(path.join(root, "lib", "sap", "format.ts")).href);
  assert.equal(fmt.REVIEW_REASON_LABEL.duplicate_payment, "Duplicate payment (fee already paid)");
  for (const k of ["gateway_unresolved", "verification_error", "unprocessed_callback", "late_success", "amount_or_reference_mismatch", "duplicate_payment", "manual_review", "verified_unconfirmed", "confirmed_not_admitted"])
    assert.ok(fmt.FINDING_KIND_LABEL[k], `finding label ${k}`);
  assert.equal(fmt.ATTEMPT_OUTCOME_LABEL.timeout, "gateway timed out");
  assert.equal(fmt.ageOf(null), "—");
  assert.equal(fmt.ageOf("2026-01-01T00:00:00Z", Date.parse("2026-01-01T05:30:00Z")), "5 h");
  assert.equal(fmt.ageOf("2026-01-01T00:00:00Z", Date.parse("2026-01-04T00:00:00Z")), "3 d");
  const pay = strip(read("app", "sap", "admin", "(portal)", "payments", "page.tsx"));
  assert.ok(pay.includes("/sap/admin/payments-overview") && pay.includes("/sap/admin/reconciliation/findings") && pay.includes("/sap/admin/reconciliation/run"), "reconciliation endpoints");
  assert.ok(/decision: "note"/.test(pay) && /!p\.is_duplicate/.test(pay), "a duplicate payment offers review notes only (no reinstate / fail / cancel)");
  assert.ok(/resolve-note/.test(pay) && /RemarkDialog/.test(pay), "review notes use the mandatory-remark dialog");
  assert.ok(/never credits, refunds, reverses or confirms/.test(read("app", "sap", "admin", "(portal)", "payments", "page.tsx")), "the page states what reconciliation does not do");
  assert.ok(/not a failed payment|not failed payments/.test(read("app", "sap", "admin", "(portal)", "payments", "page.tsx")), "gateway outages are distinguished from failed payments");
  assert.ok(/degraded: "Running, but the last cycle was not fully healthy"/.test(pay) && /last fully healthy cycle/.test(pay), "a degraded worker cycle is shown as degraded, with the last fully healthy cycle");
  const adm = strip(read("app", "sap", "admin", "(portal)", "admissions", "page.tsx"));
  assert.ok(/a\.status === "rejected"/.test(adm) && /verb: dlg/.test(adm) && /"reopen"/.test(adm), "reopen is offered only for a rejected admission and uses the remark dialog");
  const stu = strip(read("app", "sap", "(student)", "admission", "[id]", "page.tsx")) + strip(read("app", "sap", "(student)", "payments", "return", "page.tsx"));
  assert.ok(/p\.message/.test(stu), "student payment states come from the server's plain-language message");
  assert.ok(!/(payment (was )?successful|payment (is )?complete)/i.test(stu), "the student UI never claims success before the administrator's confirmation");
  ok("Phase 3: reconciliation overview, findings, duplicate-payment review (notes only), reopening, student messages");
}

{ // no placeholder controls
  for (const [name, s] of Object.entries(src)) {
    if (!name.startsWith("app/sap/") && !name.startsWith("components/sap/")) continue;
    const c = strip(s);
    assert.ok(!/onClick=\{\s*\(\)\s*=>\s*\{\s*\}\s*\}/.test(c), `${name}: empty onClick handler`);
    assert.ok(!/\b(TODO|FIXME|coming soon|lorem ipsum|placeholder button)\b/i.test(s), `${name}: placeholder text`);
    assert.ok(!/href="#"/.test(c), `${name}: dead link`);
  }
  ok("no decorative or placeholder controls");
}

{ // SAP Phase 5B — administrator Finance-request and refund queues; student view of refunded cycles
  const fr = read("app", "sap", "admin", "(portal)", "finance-requests", "page.tsx"), rf = read("app", "sap", "admin", "(portal)", "refunds", "page.tsx");
  const nav = read("lib", "sap", "session-logic.ts");
  assert.ok(/\/sap\/admin\/finance-requests/.test(nav) && /\/sap\/admin\/refunds/.test(nav), "both queues are linked from the administrator navigation");
  assert.ok(/api\.get\("\/sap\/admin\/finance-requests"/.test(fr) && /api\.get\("\/sap\/admin\/refunds"/.test(rf), "the queues read the existing list APIs");
  assert.ok(/SAP_PORTALS\.admin/.test(fr) && /SAP_PORTALS\.admin/.test(rf) && !/\/sap\/(finance|student)\//.test(fr + rf), "queues use only the administrator client and routes");
  assert.ok(/finance_request_id: req\.id/.test(fr) && /\/close`/.test(fr) && /\/reopen`/.test(fr) && /\/withdraw`/.test(fr + rf), "approvals are used through the EXISTING close / reopen actions, withdrawal through the existing routes");
  assert.ok(/RemarkDialog/.test(fr) && /RemarkDialog/.test(rf), "every action asks for a remark (mandatory in the dialog; enforced again by the backend)");
  assert.ok(!/type="number"|name="amount"|refund_amount/.test(rf), "refunds have no amount control (always in full)");
  assert.ok(!/\/initiate|\/resolve|\/check`/.test(rf), "refund initiation / resolution is Finance & Accounts only: not offered to the administrator");
  const stu = read("app", "sap", "(student)", "admission", "[id]", "page.tsx");
  assert.ok(/previous_obligations/.test(stu) && /new_payment_required/.test(stu) && /new payment is required/.test(stu), "the student sees refunded earlier cycles and that a new payment is required");
  for (const pg of ["payments", "admissions"]) assert.ok(/uuidOrNull\(new URLSearchParams/.test(read("app", "sap", "admin", "(portal)", pg, "page.tsx")), `${pg} deep link is validated as a UUID`);
  const fmt = read("lib", "sap", "format.ts");
  const m = fmt.match(/const UUID_RE = (\/.*\/i);/);
  assert.ok(m, "UUID_RE present");
  const re = new RegExp(m[1].slice(1, -2), "i");
  assert.ok(re.test("0b9f1c2e-3d4a-4b5c-8d6e-7f8091a2b3c4") && ["../audit", "", "abc", "0b9f1c2e-3d4a-4b5c-8d6e-7f8091a2b3c4/x"].every((v) => !re.test(v)), "UUID_RE accepts a UUID only");
  for (const pg of ["finance-requests", "refunds"]) { const t = read("app", "sap", "admin", "(portal)", pg, "page.tsx"); assert.ok(/offset: page \* PAGE_SIZE/.test(t) && /<Pager/.test(t), `${pg} is paginated`); }
  assert.ok(/wasReported\(e\)/.test(read("components", "sap", "ui.tsx")), "RemarkDialog reports an unreported error");
  ok("Phase 5B: admin Finance-request and refund queues (existing APIs, remark dialogs, no amount, no Finance-only actions); student refunded-cycle explanation");
}

{ // AMS-SAP academic progression screens
  const rep = read("app", "sap", "admin", "(portal)", "repeat-students", "page.tsx");
  assert.ok(/target_batch_id: batch, remark/.test(rep) && /disabled=\{!batch \|\| !remark\.trim\(\)/.test(rep), "placing a repeat student needs a batch and a remark");
  assert.ok(/<RemarkDialog[^>]*Cancel placement/.test(rep), "cancelling a placement uses the remark dialog");
  const adm = read("app", "sap", "admin", "(portal)", "admissions", "page.tsx");
  assert.ok(/a\.status === "cancelled"/.test(adm), "a cancelled admission can be reopened");
  assert.ok(/Repeat Student/.test(adm) && /Standing at/.test(adm), "admissions show the Repeat Student badge and the standing snapshot");
  const win = read("app", "sap", "admin", "(portal)", "windows", "page.tsx");
  assert.ok(/\/ams-semester/.test(win) && /Exceeds F limit/.test(win), "windows page sets the AMS semester and filters over-limit students");
  ok("AMS-SAP integration screens: remarks enforced, reopen for cancelled, standing and window semester shown");
}

console.log(`\nOK: SAP Phase 2 UI (${n} groups of checks)`);
