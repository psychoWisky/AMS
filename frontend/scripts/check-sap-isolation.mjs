#!/usr/bin/env node
// SAP Phase 1 — frontend isolation check (no frontend test framework: plain Node script, same convention as the other
// check-*.mjs scripts; run via `npm run check:sap-isolation`, which enables Node's built-in TypeScript type stripping).
//
//   Part 1 executes the real TypeScript modules: the pure portal-guard logic (`lib/sap/session-logic.ts`) and the per-portal
//          session stores (`lib/sap/session-store.ts`) against an in-memory storage — separate state per portal, separate
//          storage keys, a session of the wrong portal is never rehydrated, temporary-password gating, sign-out clears.
//   Part 2 asserts, on the source, that nothing SAP shares code, tokens, clients or caches with the AMS app, that refresh /
//          logout / expiry behave per portal, and that the route tree and the Users-page action exist.
//
// The frontend is only UX: every guarantee that matters is enforced by the backend (tests/test_sap_auth.py).
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (...p) => fs.readFileSync(path.join(root, ...p), "utf8");
const exists = (...p) => fs.existsSync(path.join(root, ...p));
const load = (...p) => import(pathToFileURL(path.join(root, ...p)).href);

let n = 0;
const ok = (msg) => { n += 1; console.log(`  ok - ${msg}`); };

// ── Part 1: behaviour ─────────────────────────────────────────────────────────────────────────────────────────────────
const logic = await load("lib", "sap", "session-logic.ts");
const { createSapSessionStore } = await load("lib", "sap", "session-store.ts");

const adminUser = { id: "a", email: "a@x", full_name: "A", portal: "admin", must_change_password: false };
const studentUser = { id: "s", email: "s@x", full_name: "S", portal: "student", must_change_password: false, student_roll: "R1" };

{ // storage keys
  assert.equal(logic.SAP_STORAGE_KEYS.admin, "sap-admin-auth");
  assert.equal(logic.SAP_STORAGE_KEYS.student, "sap-student-auth");
  assert.notEqual(logic.SAP_STORAGE_KEYS.admin, logic.SAP_STORAGE_KEYS.student);
  assert.ok(!Object.values(logic.SAP_STORAGE_KEYS).includes("ams-auth"));
  ok("each portal has its own storage key, distinct from ams-auth");
}

const memory = () => {
  const m = new Map();
  return { m, storage: { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => void m.set(k, v), removeItem: (k) => void m.delete(k) } };
};

{ // separate state
  const { m, storage } = memory();
  const admin = createSapSessionStore("admin", logic.SAP_STORAGE_KEYS.admin, storage);
  const student = createSapSessionStore("student", logic.SAP_STORAGE_KEYS.student, storage);
  admin.getState().setAuth(adminUser, "A-ACCESS", "A-REFRESH");
  assert.equal(student.getState().user, null);
  assert.equal(student.getState().access_token, null);
  student.getState().setAuth(studentUser, "S-ACCESS", "S-REFRESH");
  assert.equal(admin.getState().access_token, "A-ACCESS");
  assert.equal(student.getState().access_token, "S-ACCESS");
  assert.deepEqual([...m.keys()].sort(), ["sap-admin-auth", "sap-student-auth"]);
  assert.ok(!m.has("ams-auth"), "SAP stores never write the AMS key");
  assert.ok(!m.get("sap-admin-auth").includes("S-ACCESS") && !m.get("sap-student-auth").includes("A-ACCESS"));
  student.getState().clearAuth();
  assert.equal(student.getState().user, null);
  assert.equal(admin.getState().user.id, "a", "signing out of one portal leaves the other signed in");
  ok("portal stores hold separate state and separate persisted entries");
}

{ // persistence / rehydration, including the wrong-portal and tamper cases
  const { m, storage } = memory();
  createSapSessionStore("admin", logic.SAP_STORAGE_KEYS.admin, storage).getState().setAuth(adminUser, "A1", "A2");
  const again = createSapSessionStore("admin", logic.SAP_STORAGE_KEYS.admin, storage);
  assert.equal(again.getState().access_token, "A1");
  assert.equal(again.getState().refresh_token, "A2");
  // a student session planted under the administrator key is never rehydrated
  m.set("sap-admin-auth", JSON.stringify({ state: { user: studentUser, access_token: "X", refresh_token: "Y" }, version: 0 }));
  const tampered = createSapSessionStore("admin", logic.SAP_STORAGE_KEYS.admin, storage);
  assert.equal(tampered.getState().user, null);
  assert.equal(tampered.getState().access_token, null);
  // rotated tokens replace both
  again.getState().setAuth(adminUser, "B1", "B2");
  assert.equal(JSON.parse(m.get("sap-admin-auth")).state.refresh_token, "B2");
  ok("sessions rehydrate per portal; a wrong-portal session is rejected; rotated tokens are both saved");
}

{ // temporary password marker
  const { storage } = memory();
  const st = createSapSessionStore("student", logic.SAP_STORAGE_KEYS.student, storage);
  st.getState().setAuth(studentUser, "a", "r");
  st.getState().markPasswordChangeRequired();
  assert.equal(st.getState().user.must_change_password, true);
  st.getState().setUser({ ...st.getState().user, must_change_password: false });
  assert.equal(st.getState().user.must_change_password, false);
  createSapSessionStore("student", "k2", storage).getState().markPasswordChangeRequired(); // no user: must not throw
  ok("password-change-required marker updates the signed-in user only");
}

{ // guard decisions
  const g = (o) => logic.guardDecision({ portal: "student", mounted: true, user: studentUser, accessToken: "t", pathname: "/sap", ...o });
  assert.deepEqual(g({ mounted: false }), { action: "wait" });
  assert.deepEqual(g({ user: null }), { action: "redirect", to: "/sap/login", clear: false });
  assert.deepEqual(g({ accessToken: null }), { action: "redirect", to: "/sap/login", clear: false });
  assert.deepEqual(g({}), { action: "allow" });
  // the other portal's session never renders this portal, and is cleared
  assert.deepEqual(g({ user: adminUser }), { action: "redirect", to: "/sap/login", clear: true });
  assert.deepEqual(g({ portal: "admin", user: studentUser, pathname: "/sap/admin" }), { action: "redirect", to: "/sap/login", clear: true });
  assert.deepEqual(g({ portal: "admin", user: adminUser, pathname: "/sap/admin" }), { action: "allow" });
  assert.deepEqual(g({ portal: "admin", user: null, pathname: "/sap/admin" }), { action: "redirect", to: "/sap/login", clear: false });
  // temporary password: only the change-password page
  const tmp = { ...studentUser, must_change_password: true };
  assert.deepEqual(g({ user: tmp, pathname: "/sap" }), { action: "redirect", to: "/sap/change-password", clear: false });
  assert.deepEqual(g({ user: tmp, pathname: "/sap/change-password" }), { action: "allow" });
  assert.deepEqual(g({ user: { ...adminUser, must_change_password: true }, portal: "admin", pathname: "/sap/admin" }), { action: "redirect", to: "/sap/admin/change-password", clear: false });
  assert.deepEqual(g({ pathname: "/sap/change-password" }), { action: "allow" }, "a voluntary password change is allowed");
  ok("portal guard: login redirect, wrong-portal session cleared, temporary password confined to change-password");
}

{ // client helper logic
  const err403 = { response: { status: 403, data: { detail: { code: "password_change_required", message: "m" } } } };
  assert.equal(logic.isPasswordChangeRequired(err403), true);
  assert.equal(logic.isPasswordChangeRequired({ response: { status: 403, data: { detail: "Student access required." } } }), false);
  assert.equal(logic.isPasswordChangeRequired({ response: { status: 401, data: { detail: err403.response.data.detail } } }), false);
  assert.equal(logic.isPasswordChangeRequired(new Error("x")), false);
  for (const u of ["/sap/auth/login", "/sap/auth/admin/login", "/sap/auth/student/login", "/sap/auth/refresh"]) assert.equal(logic.isSapAuthEntry(u), true, u);
  for (const u of ["/sap/auth/me", "/sap/auth/logout", "/sap/admin/overview", "/auth/refresh", undefined]) assert.equal(logic.isSapAuthEntry(u), false, String(u));
  assert.equal(logic.sapErrorText(err403, "f"), "m");
  assert.equal(logic.sapErrorText({ response: { data: { detail: "boom" } } }, "f"), "boom");
  assert.equal(logic.sapErrorText({}, "fallback"), "fallback");
  ok("login/refresh are never silently retried; the temporary-password 403 is recognised");
}

// ── Part 2: source assertions ─────────────────────────────────────────────────────────────────────────────────────────
const sapFiles = [
  ["lib", "sap", "session-logic.ts"], ["lib", "sap", "session-store.ts"], ["lib", "sap", "portals.ts"],
  ["stores", "sap-admin.store.ts"], ["stores", "sap-student.store.ts"], ["services", "sap-api.ts"],
  ["components", "sap", "sap-login-form.tsx"], ["components", "sap", "sap-portal-shell.tsx"],
  ["components", "sap", "sap-change-password-form.tsx"], ["components", "sap", "sap-landing.tsx"],
];

{ // no code, token, client or cache is shared with the AMS app
  for (const f of sapFiles) {
    const src = read(...f);
    const name = f.join("/");
    assert.ok(!/from\s+["']@\/services\/api["']/.test(src), `${name} must not import the AMS axios client`);
    assert.ok(!/from\s+["']@\/stores\/auth\.store["']/.test(src), `${name} must not import the AMS auth store`);
    assert.ok(!/ams-auth/.test(src.replace(/\/\/.*$/gm, "")), `${name} must not touch the ams-auth storage key`);
    assert.ok(!/["'`]\/auth\/(refresh|login|logout|me)["'`]/.test(src.replace(/\/\/.*$/gm, "")), `${name} must not call the AMS auth endpoints`);
  }
  ok("no SAP module imports the AMS client/store, reads ams-auth, or calls an AMS auth endpoint");
}

{ // AMS side untouched where it matters
  const ams = read("services", "api.ts");
  assert.ok(!/sap/i.test(ams), "services/api.ts must not know about SAP");
  assert.ok(!/sap/i.test(read("stores", "auth.store.ts")), "stores/auth.store.ts must not know about SAP");
  ok("the AMS API client and auth store are untouched by SAP");
}

{ // clients
  const api = read("services", "sap-api.ts");
  assert.ok(api.includes("/sap/auth/refresh"), "SAP client refreshes through /sap/auth/refresh");
  assert.ok(/store\.getState\(\)\.setAuth\(user, access_token, rotated\)/.test(api), "both rotated tokens are saved");
  assert.ok(/p !== portal/.test(api), "a refresh response for another portal is refused");
  assert.ok(/refreshing \?\?=/.test(api), "refresh is single-flight (tokens rotate)");
  assert.ok(/_sapRetried/.test(api) && /isSapAuthEntry/.test(api), "retry once, never for login/refresh");
  assert.ok(/window\.location\.assign\(SAP_PATHS\[portal\]\.login\)/.test(api), "expiry returns to THIS portal's login");
  assert.ok(/clearAuth\(\)/.test(api), "expiry clears THIS portal's session");
  assert.ok(/createSapClient\("admin", useSapAdminStore\)/.test(api) && /createSapClient\("student", useSapStudentStore\)/.test(api), "one client per portal, bound to its own store");
  assert.ok(!/localStorage/.test(api), "clients read tokens only from their store, not raw storage");
  assert.ok(/markPasswordChangeRequired/.test(api), "403 password_change_required routes the user to change-password");
  ok("per-portal API clients: scope-aware refresh, rotation, single-flight, expiry to the right login");
}

{ // portals, shell, forms
  const portals = read("lib", "sap", "portals.ts");
  assert.ok(/admin:\s*\{\s*store: useSapAdminStore, api: sapAdminApi/.test(portals) && /student:\s*\{\s*store: useSapStudentStore, api: sapStudentApi/.test(portals));
  const shell = read("components", "sap", "sap-portal-shell.tsx");
  assert.ok(/new QueryClient\(/.test(shell) && /QueryClientProvider/.test(shell), "each portal shell owns its own query cache");
  assert.ok(/qc\.clear\(\)/.test(shell), "cache is cleared on sign-out / session replacement");
  assert.ok(/\/sap\/auth\/logout/.test(shell), "sign-out revokes the backend session");
  assert.ok(/guardDecision\(/.test(shell), "shell uses the tested guard");
  assert.ok(!/AMSSidebar/.test(shell), "the AMS sidebar is never rendered in SAP");
  const login = read("components", "sap", "sap-login-form.tsx");
  const sapApi = read("services", "sap-api.ts");
  assert.ok(/sapLogin\(/.test(login) && /\/sap\/auth\/login`/.test(sapApi), "the one login posts to /sap/auth/login with a bare request (no portal client)");
  assert.ok(!/sapAdminApi|sapStudentApi|sapFinanceApi|SAP_PORTALS\.\w+\.api/.test(login), "the login form uses no portal client: the server picks the portal");
  assert.ok(/user\.portal !== portal/.test(login) && /SAP_PORTALS\[portal\]\.store\.getState\(\)\.setAuth/.test(login), "the session is stored only in the store of the portal the server returned, and a mismatching response is refused");
  assert.ok(/must_change_password \? SAP_PATHS\[portal\]\.changePassword/.test(login), "temporary password goes to the change-password step");
  const cp = read("components", "sap", "sap-change-password-form.tsx");
  assert.ok(/current_password/.test(cp) && /\/sap\/auth\/change-password/.test(cp), "change-password sends the current password to the SAP endpoint");
  assert.ok(/must_change_password: false/.test(cp), "success lifts the gate locally");
  const landing = read("components", "sap", "sap-landing.tsx");
  assert.ok(/\/sap\/\$\{portal\}\/overview/.test(landing), "landing calls its own portal's overview route");
  ok("shell: own query cache, cleared on sign-out; login/change-password per portal; landing hits the portal's own route");
}

{ // route tree
  for (const p of [
    ["app", "sap", "login", "page.tsx"], ["app", "sap", "(student)", "layout.tsx"], ["app", "sap", "(student)", "page.tsx"],
    ["app", "sap", "(student)", "change-password", "page.tsx"],
    ["app", "sap", "admin", "login", "page.tsx"], ["app", "sap", "admin", "(portal)", "layout.tsx"], ["app", "sap", "admin", "(portal)", "page.tsx"],
    ["app", "sap", "admin", "(portal)", "change-password", "page.tsx"],
  ]) assert.ok(exists(...p), `missing ${p.join("/")}`);
  assert.ok(/portal="student"/.test(read("app", "sap", "(student)", "layout.tsx")));
  assert.ok(/portal="admin"/.test(read("app", "sap", "admin", "(portal)", "layout.tsx")));
  assert.ok(/<SapLoginForm \/>/.test(read("app", "sap", "login", "page.tsx")), "/sap/login is the one SAP login page");
  for (const old of [["admin", "login"], ["finance", "login"]]) assert.ok(/redirect\("\/sap\/login"\)/.test(read("app", "sap", old[0], old[1], "page.tsx")), `/sap/${old[0]}/login only redirects to the one login`);
  assert.ok(!exists("app", "(app)", "sap"), "SAP pages live outside the AMS (app) group");
  ok("route tree: /sap/login (the one login), /sap, /sap/change-password, /sap/admin, /sap/admin/change-password — outside (app); the old /sap/admin/login and /sap/finance/login only redirect");
}

{ // Users page action
  const users = read("app", "(app)", "users", "page.tsx");
  assert.ok(/\/auth\/users\/\$\{sapUser\?\.id\}\/roles\/replace/.test(users), "Users page uses the replace-role endpoint");
  assert.ok(/from_role: sapFromRole, to_role: sapToRole/.test(users));
  assert.ok(!/sap_admin/.test(users.match(/const GLOBAL_ROLE_OPTIONS = [^\n]*/)[0]), "sap_admin is not a plain assignable checkbox");
  assert.ok(/r !== "sap_admin"/.test(users), "the Add-User role list excludes sap_admin");
  assert.ok(/sap_admin: "SAP Administrator"/.test(read("lib", "utils.ts")));
  ok("Users page: narrow SAP Administrator conversion action over POST /auth/users/{id}/roles/replace");
}

{ // SAP Phase 4 — the Finance & Accounts portal is a third, fully separate portal
  const financeUser = { id: "f", email: "f@x", full_name: "F", portal: "finance", must_change_password: false };
  const shared = memory();
  const fin = createSapSessionStore("finance", logic.SAP_STORAGE_KEYS.finance, shared.storage);
  const adm = createSapSessionStore("admin", logic.SAP_STORAGE_KEYS.admin, shared.storage);
  assert.equal(new Set(Object.values(logic.SAP_STORAGE_KEYS)).size, 3, "three distinct storage keys");
  assert.equal(logic.SAP_STORAGE_KEYS.finance, "sap-finance-auth");
  fin.getState().setAuth(financeUser, "fa", "fr");
  assert.equal(adm.getState().access_token, null, "a Finance sign-in never touches the Administrator store");
  assert.deepEqual(logic.SAP_PATHS.finance, { login: "/sap/login", home: "/sap/finance", changePassword: "/sap/finance/change-password" });
  // a Finance session never renders another portal's pages, and vice-versa
  for (const portal of ["admin", "student"]) {
    const d = logic.guardDecision({ portal, mounted: true, user: financeUser, accessToken: "x", pathname: logic.SAP_PATHS[portal].home });
    assert.deepEqual(d, { action: "redirect", to: logic.SAP_PATHS[portal].login, clear: true }, `${portal} portal rejects a Finance session`);
  }
  assert.deepEqual(logic.guardDecision({ portal: "finance", mounted: true, user: adminUser, accessToken: "x", pathname: "/sap/finance" }), { action: "redirect", to: "/sap/login", clear: true });
  assert.equal(logic.isSapAuthEntry("/sap/auth/finance/login"), true, "Finance login is never silently retried");
  // a hand-edited storage value of the wrong portal is never rehydrated
  assert.deepEqual([...shared.m.keys()], ["sap-finance-auth"], "only the Finance key was written");
  const bad = memory(); bad.storage.setItem(logic.SAP_STORAGE_KEYS.finance, JSON.stringify({ state: { user: adminUser, access_token: "t", refresh_token: "r" }, version: 0 }));
  assert.equal(createSapSessionStore("finance", logic.SAP_STORAGE_KEYS.finance, bad.storage).getState().user, null);
  // source-level guarantees
  const api = read("services", "sap-api.ts");
  assert.ok(/sapFinanceApi = createSapClient\("finance", useSapFinanceStore\)/.test(api));
  assert.ok(/finance: \{ store: useSapFinanceStore, api: sapFinanceApi/.test(read("lib", "sap", "portals.ts")));
  for (const p of [["app", "sap", "finance", "login", "page.tsx"], ["app", "sap", "finance", "(portal)", "layout.tsx"], ["app", "sap", "finance", "(portal)", "page.tsx"],
    ["app", "sap", "finance", "(portal)", "change-password", "page.tsx"], ["app", "sap", "finance", "(portal)", "requests", "page.tsx"],
    ["app", "sap", "finance", "(portal)", "refunds", "page.tsx"], ["app", "sap", "finance", "(portal)", "payments", "page.tsx"]]) assert.ok(exists(...p), `missing ${p.join("/")}`);
  assert.ok(/portal="finance"/.test(read("app", "sap", "finance", "(portal)", "layout.tsx")) && /redirect\("\/sap\/login"\)/.test(read("app", "sap", "finance", "login", "page.tsx")));
  // Finance pages use only the Finance client and /sap/finance/** ; there is no amount input and no administration function in them
  for (const f of ["page.tsx", "requests/page.tsx", "refunds/page.tsx", "payments/page.tsx"]) {
    const src = read("app", "sap", "finance", "(portal)", ...f.split("/"));
    assert.ok(/SAP_PORTALS\.finance/.test(src) && !/SAP_PORTALS\.(admin|student)/.test(src), `${f} uses only the Finance client`);
    assert.ok(!/\/sap\/(admin|student)\//.test(src), `${f} calls only /sap/finance/**`);
    assert.ok(!/type="number"|name="amount"|refund_amount/.test(src), `${f} has no amount input (refunds are always full)`);
  }
  const reqPage = read("app", "sap", "finance", "(portal)", "requests", "page.tsx");
  assert.ok(/api\.get\(`\/sap\/finance\/requests\/\$\{id\}`\)/.test(reqPage), "the decision screen loads the request DETAIL endpoint");
  for (const t of ["Fee lines", "Payment history", "Gateway verification", "Refunds", "Programme / batch / term", "clearance:"]) assert.ok(reqPage.includes(t), `the decision screen shows: ${t}`);
  assert.ok(!/\/files\/|download/i.test(reqPage), "no clearance file or evidence download in the Finance decision screen");
  const refunds = read("app", "sap", "finance", "(portal)", "refunds", "page.tsx");
  assert.ok(/verified_with_gateway_provider: attested/.test(refunds) && /disabled=\{!remark\.trim\(\) \|\| !attested/.test(refunds), "manual resolution needs a remark and an attestation");
  assert.ok(!/retry/i.test(refunds.replace(/will \*\*not\*\* be sent again|will <strong>not<\/strong> be sent again/g, "")), "no automatic retry of Create Refund in the UI");
  // the Users page can convert an account to / from the Finance role, and never offers it as a plain extra role
  const users = read("app", "(app)", "users", "page.tsx");
  assert.ok(/value="sap_finance"/.test(users) && /r !== "sap_finance"/.test(users), "Finance role is assigned by conversion only");
  assert.ok(/sap_finance: "Finance & Accounts \(SAP\)"/.test(read("lib", "utils.ts")));
  ok("Finance portal: own storage key, store, client and guard; wrong-portal sessions rejected; full refunds only; attested manual resolution; role by conversion only");
}

{ // AMS-SAP academic progression screens
  const students = read("app", "sap", "admin", "(portal)", "students", "page.tsx");
  assert.ok(students.includes("AMS semester mapping") && students.includes("/sap/admin/integration/mapping"), "the students page has the AMS semester mapping section");
  const rep = read("app", "sap", "admin", "(portal)", "repeat-students", "page.tsx");
  assert.ok(/SAP_PORTALS\.admin/.test(rep) && !/SAP_PORTALS\.(student|finance)/.test(rep), "the repeat-students page uses only the admin client");
  assert.ok(/\/sap\/admin\/repeat-students/.test(rep) && !/["'`]\/(?!sap\/admin)[a-z]/.test(rep.replace(/import .*\n/g, "")), "the repeat-students page calls only /sap/admin/**");
  assert.ok(!/@\/(services\/api|stores\/auth)/.test(rep + students), "no AMS client or store in the new SAP screens");
  assert.ok(logic.SAP_NAV.admin.some((i) => i.href === "/sap/admin/repeat-students" && i.label === "Repeat students"), "admin nav lists Repeat students");
  ok("AMS-SAP integration screens: mapping section and repeat-students page stay in the admin portal");
}

console.log(`OK: SAP portal isolation (${n} groups of checks)`);
