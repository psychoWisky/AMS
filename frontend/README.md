# AVFU AMS — Frontend

Next.js frontend of the AVFU Academic Management System (AMS). *(This file previously contained the unmodified `create-next-app` boilerplate; it was replaced during the 2026-11-27 documentation audit with facts verified from `package.json`, the source tree and the `scripts/` folder.)*

> **Read [`AGENTS.md`](AGENTS.md) first:** this project uses a Next.js version (**16.2.6**) whose APIs and conventions may differ from older releases. Check `node_modules/next/dist/docs/` before writing framework code.

## Stack (from `package.json`)
Next.js 16.2.6 (App Router) · React 19.2.4 · TypeScript 5 · Tailwind CSS 4 · TanStack Query 5 · Zustand 5 · axios · sonner · lucide-react · framer-motion.

## Run

```bash
npm install
npm run dev        # next dev (Next.js default port 3000)
npm run build      # production build
npm run start      # serve the production build
npm run lint       # eslint
```

The API base URL is `NEXT_PUBLIC_API_URL`, defaulting to `http://localhost:8001/api/v1` (`services/api.ts`, `services/sap-api.ts`). It is read **at build time** for the production build — rebuild after changing it.
The backend is the FastAPI service in `../backend` (default port 8001).

## Structure
* `app/(app)/**` — the AMS application (staff and student pages), behind the AMS login (`app/login`).
* `app/sap/**` — the **SAP** (Semester Admission and Payment) portals, deliberately **outside** `(app)` with separate sessions: Administrator `/sap/admin/**`, Student `/sap`, `/sap/admission`, `/sap/payments`, Finance & Accounts `/sap/finance/**`. Each portal has its own login, zustand store, axios client and storage key (`sap-admin-auth`, `sap-student-auth`, `sap-finance-auth`; the AMS uses `ams-auth`). The client-side guards are UX only — the backend authorizes every request.
* `services/`, `stores/`, `lib/`, `components/` — API clients, state, shared logic (SAP-specific code lives in `lib/sap`, `components/sap`, `stores/sap-*.store.ts`, `services/sap-api.ts`).
* `scripts/*.mjs` — dependency-free checks (there is no frontend unit-test framework).

## Checks (`npm run …`)
`check:ppw-address`, `check:research-student-download`, `check:course-students`, `check:registration-card`, `check:roll-number-config`, `check:ams-refresh`, `check:sap-phase2-ui`, `check:sap-isolation`. The last three run with Node's built-in TypeScript stripping.
Also run `npx tsc --noEmit` and `npm run lint`. (Two pre-existing eslint errors exist in `app/(app)/users/page.tsx`; they are unrelated to SAP.)

## Browser tests
Playwright suites live in `../backend/tests/e2e` and are started through the backend runner, which creates a disposable database and local servers (ports 8001 and 3000 must be free) and requires a production build made with the same API URL:

```bash
cd ../backend
./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser             # SAP Phase 2 workflow
./.venv/Scripts/python.exe -m tests.e2e.run_sap_phase2_browser --finance   # SAP Finance & Accounts journeys
```


