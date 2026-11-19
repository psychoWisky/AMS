#!/usr/bin/env node
// AMS refresh-token rotation check (plain Node script, same convention as the other check-*.mjs; run via
// `npm run check:ams-refresh`). Executes the real lib/ams-refresh.ts against an in-memory storage and a fake server that
// rotates the refresh token exactly like POST /auth/refresh (the old one is revoked on use), then asserts the source wiring.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const read = (...p) => fs.readFileSync(path.join(root, ...p), "utf8");
const lib = await import(pathToFileURL(path.join(root, "lib", "ams-refresh.ts")).href);
const { createAmsRefresher, readAmsTokens, saveAmsTokens, AMS_STORAGE_KEY } = lib;

let n = 0;
const ok = (m) => { n += 1; console.log(`  ok - ${m}`); };

const memory = (initial) => {
  const m = new Map(initial ? [[AMS_STORAGE_KEY, JSON.stringify(initial)]] : []);
  return { getItem: (k) => m.get(k) ?? null, setItem: (k, v) => m.set(k, v), raw: () => JSON.parse(m.get(AMS_STORAGE_KEY)), has: () => m.has(AMS_STORAGE_KEY) };
};
const persisted = (access, refresh) => ({ state: { user: { id: "u1", email: "u@x" }, access_token: access, refresh_token: refresh }, version: 0 });

// Fake server: valid refresh tokens are one-time (rotation); an already-used or unknown one is rejected like the backend does.
function server(firstRefresh) {
  const valid = new Set([firstRefresh]);
  let issued = 0;
  const calls = [];
  return {
    calls,
    call: async (rt) => {
      calls.push(rt);
      await new Promise((r) => setTimeout(r, 5));
      if (!valid.has(rt)) throw new Error("401 Refresh token revoked.");
      valid.delete(rt);
      issued += 1;
      valid.add(`R${issued}`);
      return { access_token: `A${issued}`, refresh_token: `R${issued}` };
    },
  };
}

{ // two (and more) consecutive refresh cycles rotate both tokens
  const storage = memory(persisted("A0", "R0"));
  const srv = server("R0");
  let expired = 0; const rotated = [];
  const r = createAmsRefresher({ storage, call: srv.call, onExpired: () => { expired += 1; }, onRotated: (t) => rotated.push(t) });
  let sent = "A0";
  for (let i = 1; i <= 4; i += 1) {
    const tok = await r.recover(sent);
    assert.equal(tok, `A${i}`, `cycle ${i} returns the new access token`);
    assert.deepEqual(readAmsTokens(storage), { access_token: `A${i}`, refresh_token: `R${i}` }, `cycle ${i} stores BOTH rotated tokens`);
    sent = tok;
  }
  assert.deepEqual(srv.calls, ["R0", "R1", "R2", "R3"], "each refresh uses the refresh token rotated by the previous one");
  assert.equal(expired, 0);
  assert.equal(rotated.length, 4);
  assert.equal(storage.raw().state.user.id, "u1", "the persisted user is preserved");
  ok("four consecutive refresh cycles rotate access AND refresh token (second and later refreshes succeed)");
}

{ // the pre-fix behaviour (access token only) provably fails on the second cycle — guards against regression
  const storage = memory(persisted("A0", "R0"));
  const srv = server("R0");
  const first = await srv.call(readAmsTokens(storage).refresh_token);
  saveAmsTokens(storage, first.access_token); // old, buggy call shape: refresh token not passed
  assert.equal(readAmsTokens(storage).refresh_token, "R0");
  await assert.rejects(srv.call(readAmsTokens(storage).refresh_token), /revoked/);
  ok("saving only the access token (the old bug) fails on the second refresh");
}

{ // concurrent 401s share ONE refresh call; nobody is logged out
  const storage = memory(persisted("A0", "R0"));
  const srv = server("R0");
  let expired = 0;
  const r = createAmsRefresher({ storage, call: srv.call, onExpired: () => { expired += 1; } });
  const out = await Promise.all([r.recover("A0"), r.recover("A0"), r.recover("A0"), r.recover("A0"), r.recover("A0")]);
  assert.deepEqual(out, ["A1", "A1", "A1", "A1", "A1"]);
  assert.equal(srv.calls.length, 1, "one refresh for five concurrent 401s");
  assert.equal(expired, 0);
  assert.deepEqual(readAmsTokens(storage), { access_token: "A1", refresh_token: "R1" });
  ok("concurrent 401s are single-flight: one refresh, all callers retry with the same new token");
}

{ // a late 401 from the OLD access token reuses the already-rotated token instead of refreshing again with a stale one
  const storage = memory(persisted("A0", "R0"));
  const srv = server("R0");
  const r = createAmsRefresher({ storage, call: srv.call, onExpired: () => assert.fail("must not expire") });
  assert.equal(await r.recover("A0"), "A1");
  assert.equal(await r.recover("A0"), "A1", "late 401 carrying the old token");
  assert.equal(srv.calls.length, 1);
  ok("a late 401 carrying the superseded access token retries with the current one, no second refresh");
}

{ // refresh failure -> session expiry
  const storage = memory(persisted("A0", "R-bad"));
  const srv = server("R0");
  let expired = 0;
  const r = createAmsRefresher({ storage, call: srv.call, onExpired: () => { expired += 1; } });
  assert.equal(await r.recover("A0"), null);
  assert.equal(expired, 1, "expiry callback fires exactly once");
  // and a later failure after a success still expires correctly
  const s2 = memory(persisted("A0", "R0")); const sv2 = server("R0"); let e2 = 0;
  const r2 = createAmsRefresher({ storage: s2, call: sv2.call, onExpired: () => { e2 += 1; } });
  assert.equal(await r2.recover("A0"), "A1");
  s2.setItem(AMS_STORAGE_KEY, JSON.stringify(persisted("A1", "R-revoked")));
  assert.equal(await r2.recover("A1"), null);
  assert.equal(e2, 1);
  ok("a failed refresh (first or later) triggers session expiry");
}

{ // nothing to refresh with / signed out meanwhile
  const none = memory(null); let e = 0;
  const r = createAmsRefresher({ storage: none, call: async () => assert.fail("no call"), onExpired: () => { e += 1; } });
  assert.equal(await r.recover(null), null);
  assert.equal(e, 0, "no stored session: reject quietly, no redirect (e.g. a bad-password login 401)");
  const s = memory(persisted("A0", "R0"));
  s.setItem(AMS_STORAGE_KEY, JSON.stringify({ state: { access_token: null, refresh_token: null }, version: 0 }));
  assert.equal(await createAmsRefresher({ storage: s, call: async () => assert.fail("no call"), onExpired: () => {} }).recover("A0"), null);
  const gone = memory(null);
  saveAmsTokens(gone, "X", "Y");
  assert.equal(gone.has(), false, "saving after sign-out never resurrects a session");
  ok("no session: no refresh call, no expiry redirect; saving after sign-out does not resurrect the session");
}

{ // flat (non-wrapped) storage shape stays supported; refresh token is kept when the response omits it
  const s = memory({ access_token: "A0", refresh_token: "R0" });
  saveAmsTokens(s, "A1");
  assert.deepEqual(s.raw(), { access_token: "A1", refresh_token: "R0" });
  ok("unwrapped storage shape and an access-only response are handled");
}

// ── source wiring ────────────────────────────────────────────────────────────────────────────────────────────────────────
const strip = (s) => s.replace(/\/\/.*$/gm, "");
const api = strip(read("services", "api.ts"));
assert.ok(/createAmsRefresher\(/.test(api) && /refresher\.recover\(/.test(api));
assert.ok(/axios\.post\(`\$\{api\.defaults\.baseURL\}\/auth\/refresh`/.test(api), "refresh uses the bare axios client (no interceptor recursion)");
assert.ok(/_amsRetried/.test(api), "a request is retried at most once");
assert.ok(!/saveAccessToken/.test(api), "the access-only saver is gone");
assert.ok(!/sap/i.test(api), "the AMS client knows nothing of SAP");
const sapApi = strip(read("services", "sap-api.ts"));
assert.ok(!/ams-refresh|AMS_STORAGE_KEY|ams-auth/.test(sapApi), "the SAP clients do not use the AMS refresher or storage key");
assert.ok(!/ams-refresh/.test(strip(read("lib", "sap", "session-store.ts"))));
const store = strip(read("stores", "auth.store.ts"));
assert.ok(/AMS_TOKENS_ROTATED_EVENT/.test(store), "the in-memory AMS store follows rotated tokens");
ok("api.ts uses the shared refresher, single retry, bare refresh call; SAP clients stay independent");

console.log(`\n${n} groups passed`);
