"use client";
import { useQuery } from "@tanstack/react-query";
import { api } from "@/services/api";
import { OPEN_STATUSES, RevisionBadge, type Revision } from "@/components/ui/revision-parts";
import { useUser, useRole } from "@/stores/auth.store";
import { ROLES } from "@/lib/utils";
import { DASHBOARD_ROUTE, STUDENT_PROFILE_GATE_ALLOWLIST, visibleNav, type NavItem } from "@/lib/navigation";
import { Pencil } from "lucide-react";
import { useActionItems } from "@/lib/use-action-items";
import { SapGateBanner } from "@/components/ui/sap-gate-banner";
import Link from "next/link";

interface StudentCreditDetails {
  student: {
    roll_no: string | null;
    department_name: string | null;
    program_name: string | null;
    program_level: string | null;
  };
  credit_summary: { total_credit_taken: number };
}

// Dashboard tiles = exactly the sidebar items of the ACTIVE role (same `visibleNav` list), minus the Dashboard
// itself, in sidebar order. One-line descriptions are kept where they already existed; other tiles show name + icon.
const STUDENT_DESC: Record<string, string> = {
  "/requests": "Status and full approval history of requests",
  "/revisions": "Revise your approved Synopsis or PPW",
  "/academic-progress": "Per-course credit ledger and summary",
  "/enrollment": "Courses selected/approved for your semester",
  "/course-registration": "Select courses from semester offerings",
  "/research": "Your committee members and roles",
  "/progress-report": "Submit and track your progress report",
  "/ppw": "Proposed Programme of Work",
  "/migration": "Student migration request",
  "/comprehensive-exam": "Comprehensive examination status",
  "/result-tracking": "Track your semester results",
  "/result-management": "Published results, marksheets and grade cards",
  "/synopsis": "Research synopsis submission",
  "/thesis": "Thesis submission and status",
};
const STAFF_DESC: Record<string, string> = {
  "/requests": "Status and full approval history of requests",
  "/revisions": "Revisions of approved Synopsis, PPW and Advisory Committee",
  "/calendar": "Semesters, exam dates, holidays",
  "/courses": "Course catalog & offerings",
  "/enrollment": "Course enrollment management",
  "/grading": "Course gradesheets, approval & signatures",
  "/ug-students": "Assign UG students their professional year",
  "/ug-results": "Compile & publish UG professional-year results",
  "/result-compilation": "Compile & publish student semester results",
  "/research": "Advisory committees, PhD tracking",
  "/students": "Student details, filters and Excel export",
};
const TILE_COLORS = ["bg-blue-50 text-blue-700", "bg-teal-50 text-teal-700", "bg-purple-50 text-purple-700", "bg-orange-50 text-orange-700",
  "bg-green-50 text-green-700", "bg-indigo-50 text-indigo-700", "bg-amber-50 text-amber-700", "bg-red-50 text-red-700"];

// Request Tracker summary (BUSINESS_LOGIC.md AR): counts per tab, each linking into the tracker.
function RequestSummary() {
  const { data } = useQuery<{ counts: Record<string, number> }>({
    queryKey: ["ams-requests", "summary"],
    queryFn: async () => (await api.get("/requests/summary")).data,
  });
  const tabs: [string, string, string][] = [["new", "New", "text-sky-700"], ["pending", "Pending", "text-amber-700"],
    ["revised", "Returned for correction", "text-orange-700"], ["approved", "Approved", "text-green-700"], ["rejected", "Rejected", "text-red-700"]];
  return (
    <div className="bg-white rounded-2xl border border-gray-200 p-5 mb-6">
      <div className="flex items-center justify-between mb-3">
        <h2 className="font-bold text-gray-800">Requests</h2>
        <Link href="/requests?tab=history" className="text-sm font-semibold text-[#0D6E6E] hover:underline">View all</Link>
      </div>
      <div className="grid grid-cols-2 sm:grid-cols-5 gap-3">
        {tabs.map(([key, label, color]) => (
          <Link key={key} href={`/requests?tab=${key}`} className="rounded-xl border border-gray-200 px-3 py-2.5 hover:border-[#0D6E6E] hover:shadow-sm">
            <p className="text-sm text-gray-600">{label}</p>
            <p className={`text-2xl font-bold ${color}`}>{data?.counts[key] ?? "—"}</p>
          </Link>
        ))}
      </div>
    </div>
  );
}

// Revised Requests (BUSINESS_LOGIC.md AS): open post-approval revisions, kept apart from first-time requests.
function RevisedRequestsSection() {
  const { data = [] } = useQuery<Revision[]>({
    queryKey: ["ams-revisions", "all"],
    queryFn: async () => (await api.get("/revisions", { params: { scope: "all" } })).data,
  });
  const open = data.filter((r) => OPEN_STATUSES.includes(r.status));
  if (!data.length) return null;
  return (
    <div className="bg-white rounded-2xl border border-purple-200 p-5 mb-6">
      <div className="flex items-center justify-between mb-3">
        <h2 className="font-bold text-gray-800">Revised Requests</h2>
        <Link href="/revisions" className="text-sm font-semibold text-[#0D6E6E] hover:underline">View all</Link>
      </div>
      <div className="grid grid-cols-3 gap-3 mb-3">
        {([["Awaiting you", data.filter((r) => r.can_act || r.can_reupload).length, "text-purple-700"],
           ["Open", open.length, "text-amber-700"], ["Approved", data.filter((r) => r.status === "approved").length, "text-green-700"]] as const).map(([label, n, color]) => (
          <Link key={label} href="/revisions" className="rounded-xl border border-gray-200 px-3 py-2.5 hover:border-[#0D6E6E]">
            <p className="text-sm text-gray-600">{label}</p><p className={`text-2xl font-bold ${color}`}>{n}</p>
          </Link>
        ))}
      </div>
      <ul className="divide-y divide-gray-100">
        {open.slice(0, 5).map((r) => (
          <li key={r.id} className="py-2 flex flex-wrap items-center gap-2 text-sm">
            <RevisionBadge n={r.revision_number} /><span className="font-semibold">{r.module_label}</span>
            {r.student_name && <span className="text-gray-600">— {r.student_name}</span>}
            <span className="ml-auto text-gray-700">{r.status_label}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

// Everything waiting on this user, whichever module — each row opens the place to act. "New" = not opened yet.
function NeedsAction() {
  const { items, total } = useActionItems();
  if (!total) return null;
  return (
    <div className="bg-white rounded-2xl border border-red-200 p-5 mb-6">
      <h2 className="font-bold text-gray-800 mb-3 flex items-center gap-2">
        <span className="min-w-6 h-6 px-1.5 rounded-full bg-red-600 text-white text-xs font-bold flex items-center justify-center">{total}</span>
        Needs your action
      </h2>
      <ul className="divide-y divide-gray-100">
        {items.slice(0, 8).map((it) => (
          <li key={`${it.module}:${it.id}`}>
            <Link href={it.href} className={`flex items-center justify-between gap-3 py-2 px-2 rounded-lg hover:bg-gray-50 ${it.is_new ? "bg-sky-50" : ""}`}>
              <span className="min-w-0">
                <span className="block text-sm font-semibold text-gray-900 truncate">{it.title}</span>
                <span className="block text-xs text-gray-500 truncate">{it.module_label}{it.student_name ? ` · ${it.student_name}` : ""}{it.returned ? " · returned for correction" : it.current_stage ? ` · ${it.current_stage}` : ""}</span>
              </span>
              {it.is_new && <span className="px-2 py-0.5 rounded-full bg-sky-600 text-white text-xs font-semibold shrink-0">New</span>}
            </Link>
          </li>
        ))}
      </ul>
      {total > 8 && <Link href="/requests?tab=new" className="block mt-2 text-sm font-semibold text-[#0D6E6E] hover:underline">View all {total}</Link>}
    </div>
  );
}

function ModuleTiles({ items, describe, blocked }: { items: NavItem[]; describe: (item: NavItem) => string | undefined; blocked?: (item: NavItem) => boolean }) {
  const counts = useActionItems().countsFor(items.map((i) => i.href));
  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
      {items.map((item, i) => {
        const color = TILE_COLORS[i % TILE_COLORS.length];
        const desc = describe(item);
        if (blocked?.(item)) {
          return (
            <div key={item.href} aria-disabled="true" title="Complete your student profile first"
              className="bg-white rounded-2xl border border-gray-200 p-5 opacity-60 cursor-not-allowed select-none">
              <div className={`w-12 h-12 rounded-xl flex items-center justify-center mb-4 ${color} opacity-70`}><item.icon size={22} aria-hidden="true" /></div>
              <h3 className="font-bold text-gray-900">{item.label}</h3>
              {desc && <p className="text-sm text-gray-700 mt-1">{desc}</p>}
              <span className="inline-block mt-3 px-2 py-0.5 rounded-full text-xs font-semibold bg-gray-100 text-gray-600">Complete Profile First</span>
            </div>
          );
        }
        return (
          <Link key={item.href} href={item.href}
            className="bg-white rounded-2xl border border-gray-200 p-5 hover:shadow-md transition-all group hover:border-[#0D6E6E]">
            <div className={`w-12 h-12 rounded-xl flex items-center justify-center mb-4 ${color} relative`}>
              <item.icon size={22} aria-hidden="true" />
              {(counts[item.href] ?? 0) > 0 && <span aria-label="Needs your action" className="absolute -top-1.5 -right-1.5 min-w-5 h-5 px-1 rounded-full bg-red-600 text-white text-xs font-bold flex items-center justify-center">{counts[item.href]}</span>}
            </div>
            <h3 className="font-bold text-gray-900 group-hover:text-[#0D6E6E] transition-colors">{item.label}</h3>
            {desc && <p className="text-sm text-gray-700 mt-1">{desc}</p>}
          </Link>
        );
      })}
    </div>
  );
}

function StudentDashboard({ user }: { user: NonNullable<ReturnType<typeof useUser>> }) {
  // Reuses the existing Student Credit Details endpoint (already student-self-authorized)
  // for identity fields (Department/Programme/Roll No.) and the credit summary —
  // no new/duplicate backend endpoint introduced for the dashboard.
  const { data: progress, isError } = useQuery<StudentCreditDetails>({
    queryKey: ["ams-credit-details", user.id],
    queryFn: async () => (await api.get(`/credit-details/student/${user.id}`)).data,
    retry: false,
  });
  // Programme level from /auth/me, falling back to the credit-details payload; unknown = PG/PhD view (nothing hidden).
  const programLevel = user.program_level ?? progress?.student.program_level;
  const isUg = programLevel === "UG";

  const fallback = "—";
  const rollNo = progress?.student.roll_no ?? fallback;
  const department = progress?.student.department_name ?? fallback;
  const programme = progress?.student.program_name ?? fallback;
  const totalCreditTaken = !isError && progress ? progress.credit_summary.total_credit_taken : fallback;

  return (
    <div className="p-6 max-w-6xl mx-auto">
      {/* Identity header */}
      <div className="bg-white rounded-2xl border border-gray-200 p-5 mb-6">
        <div className="flex flex-col sm:flex-row sm:items-center gap-4">
          <div className="w-16 h-16 rounded-full bg-[#0D6E6E] flex items-center justify-center text-white text-xl font-bold flex-shrink-0" aria-hidden="true">
            {user.full_name?.trim()?.[0]?.toUpperCase() ?? "S"}
          </div>
          <div className="flex-1 grid grid-cols-2 md:grid-cols-4 gap-3 text-sm">
            <div><p className="text-gray-500">Name</p><p className="font-semibold text-gray-900">{user.full_name}</p></div>
            <div><p className="text-gray-500">Degree / Department</p><p className="font-semibold text-gray-900">{department}</p></div>
            <div><p className="text-gray-500">Programme</p><p className="font-semibold text-gray-900">{programme}</p></div>
            <div><p className="text-gray-500">Roll No.</p><p className="font-semibold text-gray-900 font-mono">{rollNo}</p></div>
          </div>
          <Link
            href="/student-management"
            className="flex items-center gap-1.5 px-3 py-2 rounded-xl text-sm font-semibold text-[#0D6E6E] bg-[#E6F4F4] hover:bg-[#d3ecec] transition-colors flex-shrink-0"
          >
            <Pencil size={14} /> Edit
          </Link>
        </div>
      </div>

      <SapGateBanner />

      {/* Mandatory profile completion (Section 28.14/28.15) — backend is authoritative
          via require_complete_profile; this banner is UX only. */}
      {!user.profile_complete && (
        <div className="bg-amber-50 border border-amber-300 text-amber-900 rounded-2xl p-4 mb-6 text-sm">
          <span className="font-bold">Complete your student profile before continuing.</span>{" "}
          Some actions (such as Course Registration) require your Date of Birth, Gender, Blood Group, Father&apos;s Name, ABC ID, and Address to be filled in.{" "}
          <Link href="/student-management" className="underline font-semibold">Complete Profile</Link>
        </div>
      )}

      {/* Course Registration eligibility warning — exact confirmed wording (BUSINESS_LOGIC.md K.2).
          Displayed unconditionally as a placeholder: the exact trigger condition is an
          open business question (see STUDENT_SIDE_IMPLEMENTATION_PLAN.md Section 24). */}
      {/* Not for UG students: their courses are allocated automatically (no registration card), and research credits are PG/PhD only. */}
      {!isUg && <div className="bg-amber-50 border border-amber-300 text-amber-900 rounded-2xl p-4 mb-6 text-sm">
        <span className="font-bold">Course Registration:</span> All students are required to submit their course registration cards. Failure to submit the course registration card will result in ineligibility to appear for examinations.
      </div>}

      {/* Student Research Credit summary */}
      {!isUg && <div className="bg-white rounded-2xl border border-gray-200 p-5 mb-6">
        <h2 className="font-bold text-gray-800 mb-3">Student Research Credit</h2>
        <div className="grid grid-cols-2 md:grid-cols-4 gap-4 text-sm">
          <div><p className="text-gray-500">Total Credit Taken</p><p className="text-xl font-bold text-[#0D6E6E]">{totalCreditTaken}</p></div>
          <div><p className="text-gray-500">Thesis Evaluation</p><p className="text-xl font-bold text-gray-400">{fallback}</p></div>
          <div><p className="text-gray-500">Total</p><p className="text-xl font-bold text-gray-400">{fallback}</p></div>
          <div><p className="text-gray-500">Remaining Credit</p><p className="text-xl font-bold text-gray-400">{fallback}</p></div>
        </div>
      </div>}

      {/* Module tiles — the same items as the sidebar. Section 28.15: an incomplete profile gates every tile except
          the allowlisted ones (same list the layout's route gate uses). */}
      <NeedsAction />
      <RequestSummary />
      {!isUg && <RevisedRequestsSection />}
      <h2 className="font-bold text-gray-800 mb-3">Modules</h2>
      <ModuleTiles items={visibleNav("student", programLevel).filter((n) => n.href !== DASHBOARD_ROUTE)}
        describe={(n) => STUDENT_DESC[n.href]}
        blocked={(n) => !user.profile_complete && !STUDENT_PROFILE_GATE_ALLOWLIST.some((p) => n.href.startsWith(p))} />
    </div>
  );
}

export default function DashboardPage() {
  const user = useUser();
  const role = useRole();

  const { data: notifications = [] } = useQuery({
    queryKey: ["ams-notifications"],
    queryFn: async () => (await api.get("/notifications?unread_only=true")).data,
  });

  if (role === "student" && user) {
    return <StudentDashboard user={user} />;
  }

  // Staff/admin dashboard: one tile per sidebar item of the active role (previously a fixed list of 7 cards).
  const tiles = visibleNav(role).filter((n) => n.href !== DASHBOARD_ROUTE);
  const describe = (n: NavItem) => n.href === "/notifications" ? `${notifications.length} unread` : STAFF_DESC[n.href];

  return (
    <div className="p-6 max-w-6xl mx-auto">
      <div className="mb-8">
        <h1 className="text-3xl font-bold text-gray-900">Welcome back, {user?.full_name}!</h1>
        <p className="text-gray-700 mt-1">{ROLES[role as keyof typeof ROLES] ?? role} · AVFU Academic Management System</p>
      </div>

      {/* Quick info */}
      <div className="mb-6 bg-white rounded-2xl border border-gray-200 p-5">
        <h2 className="font-bold text-gray-800 mb-3">Your Profile</h2>
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-4 text-sm">
          <div><p className="text-gray-700">Name</p><p className="font-semibold">{user?.full_name}</p></div>
          <div><p className="text-gray-700">Role</p><p className="font-semibold">{ROLES[role as keyof typeof ROLES] ?? role}</p></div>
          <div><p className="text-gray-700">Email</p><p className="font-semibold break-all">{user?.email}</p></div>
          <div><p className="text-gray-700">Designation</p><p className="font-semibold">{user?.designation ?? "—"}</p></div>
          {/* Your Profile Department/College display task — the CURRENTLY
              ACTIVE department/session context (see auth.store.ts's
              department_name/college_name docs); updates on the next request
              after a role/department switch, no logout required. */}
          <div><p className="text-gray-700">Department</p><p className="font-semibold">{user?.department_name ?? "Not assigned"}</p></div>
          <div><p className="text-gray-700">College/Outstation</p><p className="font-semibold">{user?.college_name ?? "Not assigned"}</p></div>
        </div>
      </div>
      <NeedsAction />
      <RequestSummary />
      <RevisedRequestsSection />
      <ModuleTiles items={tiles} describe={describe} />

    </div>
  );
}
