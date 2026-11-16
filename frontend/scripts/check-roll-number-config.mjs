#!/usr/bin/env node
// Regression check (no frontend test framework — plain Node script, same convention as the
// other check-*.mjs scripts): the Administration page exposes a Roll Number Configuration
// tab backed by the real /admin/roll-number-configs endpoints (no hard delete, college ->
// programme options restricted to the college's own associations), and the Orientation
// modal keeps submitting the academic_year LABEL while adding the calendar id alongside it.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const read = (...p) => fs.readFileSync(path.join(__dirname, "..", ...p), "utf8");

const admin = read("app", "(app)", "admin", "page.tsx");
assert.ok(/const TABS = \[[^\]]*"rollnumbers"[^\]]*\]/.test(admin), "TABS must include the rollnumbers tab");
assert.ok(admin.includes('rollnumbers: "Roll Number Configuration"'), "tab label must be 'Roll Number Configuration'");
assert.ok(admin.includes('api.get("/admin/roll-number-configs")'), "must list via GET /admin/roll-number-configs");
assert.ok(admin.includes('api.post("/admin/roll-number-configs"'), "must create via POST");
assert.ok(/api\.put\(`\/admin\/roll-number-configs\/\$\{/.test(admin), "must update/activate/deactivate via PUT");
assert.ok(!/api\.delete\(`\/admin\/roll-number-configs/.test(admin), "configurations must never be hard-deleted from the UI");
assert.ok(/\/admin\/colleges\/\$\{rollForm\.college_id\}\/programs/.test(admin), "programme options must come from the chosen college's associations");
assert.ok(admin.includes("Roll Numbers Issued"), "must show whether a configuration has issued roll numbers");

const orient = read("app", "(app)", "orientation", "page.tsx");
assert.ok(/academic_year: form\.academic_year/.test(orient), "must still submit the academic_year label string");
assert.ok(/academic_calendar_id: form\.academic_calendar_id/.test(orient), "must send the selected calendar id alongside the label");
assert.ok(/<option key=\{c\.id\} value=\{c\.id\}>/.test(orient), "calendar options must be keyed and valued by calendar id");
assert.ok(!/calendars\.find\(\(c\) => c\.academic_year ===/.test(orient), "must never pick a calendar by matching its (non-unique) label");
assert.ok(/labelCount/.test(orient) && /c\.name/.test(orient) && /c\.status/.test(orient), "duplicate labels must be disambiguated (name/status/dates)");
assert.ok(/LEGACY_YEAR/.test(orient), "legacy candidates (no calendar reference) must keep a selectable legacy option");
assert.ok(!/academic_year: (academicCalendarId|calendar)/.test(orient), "the calendar id must never replace the label");

assert.ok(/disabled=\{!!editRoll\?\.has_issued\}/.test(admin), "the code input must be locked once a configuration has issued rolls");

const students = read("app", "(app)", "students", "page.tsx");
assert.ok(/student_roll_reason/.test(students), "changing a roll number must send an audit reason");

console.log("OK: roll number configuration tab + orientation calendar-id submission");
