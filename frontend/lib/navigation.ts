import {
  LayoutDashboard, ListChecks, CalendarDays, BookOpen, Users, ClipboardList,
  BarChart3, FlaskConical, Bell, GraduationCap, FileText, ClipboardCheck, IdCard, UserCog, ShieldCheck, FileSpreadsheet, ScrollText, UserSearch, LayoutGrid, GitBranch, TrendingUp, FilePen, Scale, Stethoscope,
  type LucideIcon,
} from "lucide-react";
// Incharge Academic Cell scope-split task (this revision) — the single
// `incharge_academic_cell` role string used throughout this file's `roles`
// arrays is replaced by this shared 4-item list (see lib/utils.ts).
import { INCHARGE_ROLES } from "./utils";
import { DEAN_ROLES, UG_INCHARGE_ROLES } from "./ug";

export const DASHBOARD_ROUTE = "/dashboard";

// `studentLevels`: for a STUDENT session only, the programme levels the item is for (PG/PhD-only workflows). A student
// whose level is not (yet) known still sees it — never hide a PG/PhD module by accident. Staff are unaffected.
export interface NavItem { label: string; icon: LucideIcon; href: string; roles: string[]; hidden?: boolean; studentLevels?: string[]; }

const PG_PHD = ["PG", "PhD"];

// Single source of truth for which ACTIVE role may open which page: the
// sidebar renders its links from this list and the (app) layout's route guard
// enforces it (see `canAccessRoute`). An empty `roles` array means any
// authenticated role. This is UX protection only — every backend endpoint
// still authorizes independently.
export const NAV: NavItem[] = [
  { label: "Dashboard",       icon: LayoutDashboard, href: "/dashboard",    roles: [] },
  // Request Tracker (BUSINESS_LOGIC.md AR) — every role; the backend decides which requests each user sees.
  { label: "Request Tracker", icon: ListChecks,      href: "/requests",     roles: [] },
  // Revised Requests (BUSINESS_LOGIC.md AS) — post-approval revisions of Synopsis / PPW / Advisory Committee.
  // Every role; for students PG/PhD only (Synopsis / PPW / Advisory Committee revisions do not exist for UG).
  { label: "Revised Requests", icon: FilePen,        href: "/revisions",    roles: [], studentLevels: PG_PHD },
  { label: "Academic Calendar",icon: CalendarDays,   href: "/calendar",     roles: ["super_admin","hod","faculty","student"] },
  // "faculty" deliberately excluded here (BUSINESS_LOGIC.md Section N — Faculty
  // has no need for a generic all-courses catalog; their course-relevant view
  // is "Teacher Courses" (their own assigned offerings) below.
  // "student" also excluded (Student/Faculty module-cleanup task, this
  // revision) — the generic Course Catalogue is not a confirmed student
  // module (absent from BUSINESS_LOGIC.md K.7); students see eligible
  // offered courses via Course Registration and their own history via My
  // Courses. The `GET /courses`/`GET /courses/offerings/all` backend
  // endpoints and this route are UNCHANGED — Super Admin/HOD still need
  // them for Course Management exactly as before.
  { label: "Courses",         icon: BookOpen,        href: "/courses",      roles: ["super_admin","hod"] },
  // Course Students task (this revision, BUSINESS_LOGIC.md Section L.5 /
  // STUDENT_SIDE_IMPLEMENTATION_PLAN.md CR-7) — browse offerings and view
  // their enrolled-student roster. DPGS/Incharge Academic Cell get global,
  // cross-college/cross-department read access (backend: `GET /enrollment/
  // offering/{id}` now authorizes them via a dedicated read-only branch,
  // never through `_authorize_offering_management`, which still gates every
  // write endpoint unchanged). HOD keeps its existing department-scoped
  // access (same `_authorize_offering_management` HOD branch as before).
  { label: "Course Students", icon: Users,           href: "/course-students", roles: ["super_admin","hod",...INCHARGE_ROLES,"dpgs"] },
  // "hod" deliberately excluded here (BUSINESS_LOGIC.md Section N.1) — HOD's
  // course-offering management already lives at Courses -> Offer Course;
  // this page is instructor-assigned "my courses" and does not apply to HOD.
  { label: "Teacher Courses", icon: BookOpen,        href: "/teacher-courses", roles: ["super_admin","faculty"] },
  { label: "Faculties",       icon: UserCog,         href: "/faculties",    roles: ["hod"] },
  // Read-only list of the faculty of the Dean's own college.
  { label: "College Faculty", icon: UserCog,         href: "/college-faculty", roles: [...DEAN_ROLES] },
  // "student" deliberately excluded here — Course Registration is now the
  // single student-facing course selection/enrollment workflow; this page
  // remains staff-only "Enrollment Management" (review/approve per-offering
  // requests) for every other role.
  // "faculty" also excluded (Student/Faculty module-cleanup task, this
  // revision) — this legacy, non-registration-stage-aware view is fully
  // superseded for Faculty by "Course Request" below (the confirmed module
  // per BUSINESS_LOGIC.md M.9, already correctly scoped to the faculty's own
  // assigned offerings). Kept for Super Admin/HOD, who may still
  // legitimately use it as a cross-department administrative tool — the
  // route/page/backend are unchanged.
  { label: "Enrollment",      icon: ClipboardList,   href: "/enrollment",   roles: ["super_admin","hod"] },
  // My Courses task (this revision) — same route (`/enrollment`), a
  // separate nav entry so students see the confirmed "My Courses" label
  // (BUSINESS_LOGIC.md K.7) instead of the staff-facing "Enrollment" label;
  // the route itself branches on role internally, unchanged.
  { label: "My Courses",      icon: BookOpen,        href: "/enrollment",   roles: ["student"] },
  { label: "Course Registration",icon: ClipboardCheck,href: "/course-registration", roles: ["student"], studentLevels: PG_PHD },
  // Incharge Academic Cell / DPGS task (this revision) — both are global
  // roles that approve Course Registration Cards after HOD (Section 12);
  // this page hosts their approval queue exactly like it already does for
  // HOD/Faculty.
  { label: "Course Request",  icon: ClipboardList,   href: "/course-request", roles: ["super_admin","hod","faculty",...INCHARGE_ROLES,"dpgs"] },
  { label: "Academic Progress",icon: GraduationCap,  href: "/academic-progress", roles: ["super_admin","hod","faculty","student",...INCHARGE_ROLES,"dpgs"] },
  // Gradesheet/Result task — the course-wise Gradesheet: instructors manage their assigned
  // courses' gradesheets; HOD / Incharge Academic Cell / DPGS / Controller of Examination review,
  // approve (= sign) or revert them. Super Admin is deliberately NOT a workflow actor here (the
  // backend allows it read-only by id only). Result Compilation is the CoE's own page; Result
  // Tracking / Result Management are the student's own pages.
  { label: "Gradesheet",      icon: BarChart3,       href: "/grading",      roles: ["faculty","hod",...INCHARGE_ROLES,"dpgs","controller_of_examination"] },
  { label: "PG Result Compilation", icon: ClipboardCheck, href: "/result-compilation", roles: ["controller_of_examination"] },
  { label: "UG Professional Year", icon: GraduationCap, href: "/ug-students", roles: ["super_admin", ...UG_INCHARGE_ROLES] },
  { label: "UG Result Compilation", icon: ClipboardCheck, href: "/ug-results", roles: ["controller_of_examination"] },
  // UG Moderation (mandatory before a UG professional-year result is published): committees are formed by the UG Incharge / Super Admin, members are
  // appointed by the UG Incharge / Super Admin, Professor 1 proposes, Professor 2 approves, the Dean gives final approval. A faculty member / HOD sees only the
  // committees they sit on (backend-filtered).
  { label: "UG Moderation", icon: Scale, href: "/ug-moderation", roles: ["super_admin", "controller_of_examination", ...DEAN_ROLES, ...UG_INCHARGE_ROLES, "faculty", "hod"] },
  // UG Internship: the CoE forwards eligible students to the Director, Veterinary Clinical Complex, who records S / US; the CoE compiles and publishes the final result.
  { label: "UG Internship", icon: Stethoscope, href: "/ug-internship", roles: ["super_admin", "controller_of_examination", "vcc_director"] },
  { label: "Student Results", icon: GraduationCap, href: "/student-results", roles: ["faculty","hod",...INCHARGE_ROLES,"dpgs","controller_of_examination"] },
  { label: "Result Tracking", icon: TrendingUp,      href: "/result-tracking",   roles: ["student"] },
  { label: "Result Management", icon: FileText,      href: "/result-management", roles: ["student"] },
  // Admission/Admit Card hiding task (this revision) — AVFU does not currently
  // need these modules exposed in AMS. `hidden: true` removes the entry from
  // the sidebar (see sidebar.tsx's `visible` filter) ONLY — the entry stays in
  // NAV so `canAccessRoute` keeps enforcing the exact same role gate as before
  // for anyone who navigates to the URL directly (no authorization change).
  // The page implementation, backend router, models, and data are all
  // untouched; this is a UI-visibility change only, reversible by deleting
  // this `hidden: true` line.
  { label: "Admit Card",      icon: FileText,        href: "/admit-card",   roles: ["super_admin","hod","student"], hidden: true },
  // Advisory Committee naming task (this revision) — visible label only;
  // the route (/research), page component, and API endpoints are unchanged.
  // Incharge Academic Cell / DPGS task — both approve committees after HOD
  // (Section 23/25/26), global (no department restriction).
  { label: "Advisory Committee", icon: FlaskConical,  href: "/research",     roles: ["super_admin","hod","faculty","student",...INCHARGE_ROLES,"dpgs"], studentLevels: PG_PHD },
  // See "Admit Card" comment above — same hiding task, same mechanism.
  { label: "Admissions",      icon: ClipboardCheck,  href: "/admissions",   roles: ["super_admin"], hidden: true },
  { label: "Orientation",     icon: ClipboardCheck,  href: "/orientation",  roles: ["super_admin"] },
  { label: "Student Management",icon: IdCard,        href: "/student-management", roles: ["student"] },
  // Bulk Faculty/User Excel Upload task (this revision) — a bulk-created
  // account has no profile-editing UI anywhere today (PATCH /auth/me was
  // already role-agnostic on the backend but had no non-student frontend
  // consumer); "My Profile" is the minimum new page for every OTHER role to
  // self-complete DOB/Gender/Blood Group/Father's Name/Address/ABC ID/Mobile
  // later, exactly as AVFU asked. Deliberately excludes "student" — that
  // role already has its own, unchanged "Student Management" page above.
  { label: "My Profile",       icon: IdCard,         href: "/my-profile", roles: ["super_admin","hod","faculty",...INCHARGE_ROLES,"dpgs"] },
  { label: "PPW",              icon: FileSpreadsheet, href: "/ppw",          roles: ["student"], studentLevels: PG_PHD },
  // Incharge Academic Cell / DPGS task — both approve PPWs after HOD
  // (Section 19/20), global (no department restriction).
  { label: "PPW Approvals",   icon: ClipboardCheck,  href: "/ppw/approvals", roles: ["hod","faculty",...INCHARGE_ROLES,"dpgs","super_admin"] },
  // Synopsis (First Synopsis) — the student's own page, and the approver inbox for every role that appears in the
  // approval chain. Both are UX gates only; each backend endpoint authorizes independently from the active session.
  { label: "Synopsis",         icon: ScrollText,      href: "/synopsis",     roles: ["student"], studentLevels: PG_PHD },
  // External Examiner Selection — the Major Advisor's own proposal page (never a student route:
  // the student has zero access to this module, by confirmed requirement), the shared approver
  // inbox, and the Vice Chancellor's own read-only institutional dashboard.
  { label: "External Examiners", icon: UserSearch,    href: "/external-examiners", roles: ["faculty"] },
  { label: "Examiner Approvals", icon: ClipboardCheck, href: "/external-examiners/approvals", roles: ["hod","faculty",...INCHARGE_ROLES,"dpgs","vice_chancellor"] },
  { label: "VC Dashboard",     icon: LayoutGrid,      href: "/vc-dashboard", roles: ["vice_chancellor"] },
  { label: "Synopsis Approvals", icon: ClipboardCheck, href: "/synopsis/approvals", roles: ["hod","faculty",...INCHARGE_ROLES,"dpgs"] },
  // Thesis Management — the student's own page (Initial + Final Thesis) and ONE shared inbox with
  // Initial Thesis / Final Thesis filter buttons for every role in the approval chain (Advisory
  // Committee/Major Advisor/HOD/Librarian/Incharge Academic Cell/DPGS); Super Admin and the Vice
  // Chancellor get the same page as a read-only list of every submitted thesis.
  { label: "Thesis Management", icon: FileText,        href: "/thesis",        roles: ["student"], studentLevels: PG_PHD },
  { label: "Thesis Approvals",  icon: ClipboardCheck,  href: "/thesis/approvals", roles: ["hod","faculty","librarian",...INCHARGE_ROLES,"dpgs","super_admin","vice_chancellor"] },
  // Thesis Seminar Certificate (PG 25) — a distinct, pre-submission workflow (Sections 8-17 of
  // the confirmed rules), not part of the post-submission approval chain above. HOD records the
  // seminar outcome for their own department; Faculty sign as Advisory Committee members. HOD
  // can also be an Advisory Committee member on OTHER students' theses, hence both roles here.
  { label: "Thesis Seminar Certificate (PG 25)", icon: ClipboardList, href: "/thesis/pg25", roles: ["hod","faculty"] },
  // Final Thesis's two independent generated-document workflows (Form PG-25(A), Viva Voce
  // Certificate) — Major Advisor/Committee (faculty, possibly also HOD holding a committee
  // seat), HOD final-department approval, and (new for Final Thesis) Incharge Academic Cell /
  // DPGS, who never had an Initial-Thesis-PG25 equivalent screen.
  { label: "Final Thesis Approvals", icon: ClipboardList, href: "/thesis/final-approvals", roles: ["hod","faculty",...INCHARGE_ROLES,"dpgs"] },
  { label: "My Evaluations",   icon: ClipboardCheck,  href: "/thesis/evaluations", roles: ["external_examiner"] },
  // Student Migration — the student's own page (create/track their applications; at most one
  // active at a time, backend-enforced) and the single Registrar's approval inbox. No other
  // role is involved in this workflow (Section 1 of the confirmed requirements).
  { label: "Migration Management", icon: GitBranch,   href: "/migration",          roles: ["student"] },
  { label: "Migration Approvals",  icon: ClipboardCheck, href: "/migration/approvals", roles: ["registrar"] },
  // Student Progress Report — the student's own page (one report per academic year +
  // semester, database-enforced) and the shared approver inbox for every role in the
  // confirmed chain (Major Advisor/Committee Member = Faculty, HOD, Incharge Academic
  // Cell, DPGS). Distinct from "/academic-progress", which is unrelated Credit Details.
  { label: "Progress Report",      icon: ClipboardList, href: "/progress-report",     roles: ["student"], studentLevels: PG_PHD },
  { label: "Progress Report Approvals", icon: ClipboardCheck, href: "/progress-report/approvals", roles: ["hod","faculty",...INCHARGE_ROLES,"dpgs","super_admin","vice_chancellor"] },
  // Comprehensive Examination — one page serves the student's own application and every
  // approver role in the confirmed chain (Major Advisor/HOD/Incharge Academic Cell/DPGS), plus
  // the Vice Chancellor for the PhD External Panel's final selection stage.
  { label: "Comprehensive Exam", icon: ClipboardCheck, href: "/comprehensive-exam", roles: ["student","hod","faculty",...INCHARGE_ROLES,"dpgs","vice_chancellor","super_admin"], studentLevels: PG_PHD },
  { label: "Users",           icon: Users,           href: "/users",        roles: ["super_admin"] },
  // All Student Details (BUSINESS_LOGIC.md AU): Super Admin edits; VC/DPGS/Registrar/CoE read all; Incharge reads
  // their programme scope; HOD their department (the backend scopes every request). Faculty see their students only
  // through the Advisory Committee section. Distinct from "/student-management", a student's OWN profile page.
  { label: "Student Profile", icon: GraduationCap,   href: "/students",     roles: ["super_admin","vice_chancellor","dpgs","registrar","controller_of_examination",...INCHARGE_ROLES,...DEAN_ROLES,"hod","faculty"] },
  { label: "Administration",  icon: ShieldCheck,     href: "/admin",        roles: ["super_admin"] },
  { label: "Notifications",   icon: Bell,            href: "/notifications",roles: [] },
];

// The menu the ACTIVE role sees — the single list behind both the sidebar and the Dashboard tiles, so the two can
// never drift apart. `hidden` entries stay route-accessible (canAccessRoute below) but are not listed.
export function visibleNav(role: string | null | undefined, programLevel?: string | null): NavItem[] {
  return NAV.filter((n) => !n.hidden && (n.roles.length === 0 || !role || n.roles.includes(role)) && levelAllows(n, role, programLevel));
}

// A known student programme level outside the item's `studentLevels` hides it (UG students: no PG/PhD workflows).
function levelAllows(n: NavItem, role: string | null | undefined, programLevel?: string | null): boolean {
  return !(role === "student" && programLevel && n.studentLevels && !n.studentLevels.includes(programLevel));
}

// A student with an incomplete profile may only open these (the layout redirects everything else).
export const STUDENT_PROFILE_GATE_ALLOWLIST = ["/dashboard", "/student-management", "/notifications"];

// Which roles may open `pathname`, from the most specific matching NAV entry
// (so "/ppw/approvals" is not governed by "/ppw"). Several entries may share
// one href (e.g. "Enrollment"/"My Courses") — their roles are combined. A
// path matching no entry is left to Next's own 404 handling.
export function canAccessRoute(pathname: string, activeRole: string | null | undefined, programLevel?: string | null): boolean {
  let bestHref = "";
  for (const item of NAV) {
    if ((pathname === item.href || pathname.startsWith(item.href + "/")) && item.href.length > bestHref.length) bestHref = item.href;
  }
  if (!bestHref) return true;
  const entries = NAV.filter((n) => n.href === bestHref);
  if (entries.some((n) => n.roles.length === 0 && levelAllows(n, activeRole, programLevel))) return true;
  return !!activeRole && entries.some((n) => n.roles.includes(activeRole) && levelAllows(n, activeRole, programLevel));
}
