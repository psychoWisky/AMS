"use client";
import { useState, useMemo } from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import { api } from "@/services/api";
import { useRole, useActiveDepartmentId } from "@/stores/auth.store";
import { toast } from "sonner";
import { UG_YEAR_LABELS } from "@/lib/ug";
import { ADMIN_ROLES, COURSE_CATEGORY_LABELS, CREDIT_TYPE_LABELS, levelLabel, RESEARCH_ASSIGNMENT_TYPE_LABELS, researchAssignmentTypeLabel } from "@/lib/utils";
import { BookOpen, Plus, Search, Loader2, Globe, EyeOff, Pencil, Trash2, X, Crown, UserPlus, Upload } from "lucide-react";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { CourseBulkUploadModal } from "@/components/ui/course-bulk-upload-modal";

interface Course {
  id: string; course_number: string; title: string; credit_structure: string;
  credit_theory: number; credit_practical: number;
  course_type: string; category: string | null; credit_type: string | null;
  program_level: string; status: string; department_id: string | null;
  department_name: string | null; college_name: string | null;
  is_research: boolean; is_compulsory: boolean; is_ncc?: boolean;
}
interface Offering {
  id: string; calendar_id: string; academic_year: string | null;
  course_number: string; course_title: string; program_level: string | null; credit_structure: string;
  category: string | null; credit_type: string | null; is_research: boolean;
  semester_id: string; semester_name: string | null; professional_year?: number | null; ug_program_id?: string | null; section: string | null; practical_group: string | null; max_enrollment: number;
  // Research Course Assignment Strategy task — offering-level strategy
  // (null for every non-Research-category offering).
  research_assignment_type: string | null;
  enrolled_count: number; status: string; faculty_names: string[];
  faculty: { id: string; name: string | null; is_leader: boolean }[];
  department_id: string | null; department_name: string | null; stream: string | null;
}
interface OfferingInstructor { id: string; name: string; designation: string | null; department_name: string | null; role: string; is_leader: boolean; }
interface OfferingDetail extends Offering { faculty: OfferingInstructor[]; }
interface Calendar { id: string; name: string; academic_year: string; }
interface Semester { id: string; calendar_id: string; name: string; }
interface FacultyUser { id: string; full_name: string; designation: string | null; departments?: string[]; }
interface DepartmentOpt { id: string; name: string; code: string; stream: string | null; }
const CATEGORY_OPTIONS = Object.keys(COURSE_CATEGORY_LABELS);
const CREDIT_TYPE_OPTIONS = Object.keys(CREDIT_TYPE_LABELS);
const LEVELS = ["UG","PG","PhD"];
const STATUS_COLOR: Record<string, string> = { active: "bg-green-100 text-green-700", inactive: "bg-gray-100 text-gray-600", archived: "bg-red-100 text-red-700", draft: "bg-gray-100 text-gray-700", published: "bg-green-100 text-green-700", closed: "bg-red-100 text-red-700" };
const MAX_OFFERING_FACULTY = 3;

const EMPTY_COURSE_FORM = { course_number: "", title: "", credit_theory: "3", credit_practical: "0", program_level: "", category: "", credit_type: "", status: "active", department_id: "", is_ncc: false };

export default function CoursesPage() {
  const role = useRole();
  // The department of the ACTIVE role assignment (server-authoritative, updated
  // on every role switch) — never the legacy `user.department_id`, which does
  // not change when a multi-department user switches assignment.
  const activeDepartmentId = useActiveDepartmentId();
  const qc = useQueryClient();
  const isAdmin = role ? ADMIN_ROLES.includes(role) : false;
  const isHod = role === "hod";
  const [tab, setTab] = useState<"courses" | "offerings">("courses");
  const [search, setSearch] = useState("");
  const [levelFilter, setLevelFilter] = useState("");
  // Course Management filters (frontend-only: GET /courses already returns the whole list). "Credit Type" is `credit_type` (credit / non_credit) and "Course Type" is
  // `category` (optional / core / compulsory / ...) - NOT the separate database `course_type` field (theory / practical / both). "" = All.
  const [creditTypeFilter, setCreditTypeFilter] = useState("");
  const [categoryFilter, setCategoryFilter] = useState("");

  // Course Management state
  const [showCreate, setShowCreate] = useState(false);
  const [editCourse, setEditCourse] = useState<Course | null>(null);
  const [form, setForm] = useState(EMPTY_COURSE_FORM);
  const [confirm, setConfirm] = useState<{ action: () => void; title: string; message: string; confirmLabel: string; confirmClassName?: string } | null>(null);
  // Bulk Course Upload task (this revision) — HOD/Super Admin only, same
  // `canManage` gate as the individual Add Course button; the backend
  // independently enforces the identical SUPER_ADMIN/HOD authorization.
  const [showBulkUpload, setShowBulkUpload] = useState(false);

  // Offer Course state
  const [offerCalendarId, setOfferCalendarId] = useState("");
  const [offerSemesterId, setOfferSemesterId] = useState("");
  const [offerLevel, setOfferLevel] = useState("");
  const [showOfferingCreate, setShowOfferingCreate] = useState(false);
  const [offeringForm, setOfferingForm] = useState({ calendar_id: "", semester_id: "", course_id: "", section: "", max_enrollment: "60", department_id: "", research_assignment_type: "" });
  // UG offering: the target UG programme + professional year replace the semester.
  const [ugProgramId, setUgProgramId] = useState("");
  const [ugYear, setUgYear] = useState("");
  const [facultySearch, setFacultySearch] = useState("");
  const [facultyOpen, setFacultyOpen] = useState(false);
  const [selectedFaculty, setSelectedFaculty] = useState<{ id: string; name: string; dept?: string }[]>([]);
  // "Include faculty from other departments" (the HODs agreed outside AMS): shared by the Create and Edit offering modals like the rest of the faculty state.
  const [otherDepts, setOtherDepts] = useState(false);
  const [leaderId, setLeaderId] = useState("");
  const [selectedOffering, setSelectedOffering] = useState<OfferingDetail | null>(null);

  const { data: departments = [] } = useQuery<DepartmentOpt[]>({
    queryKey: ["ams-departments"],
    queryFn: async () => (await api.get("/departments")).data,
  });
  const hodDept = departments.find((d) => d.id === activeDepartmentId);

  const { data: courses = [], isLoading } = useQuery<Course[]>({
    queryKey: ["ams-courses"],
    queryFn: async () => (await api.get("/courses")).data,
  });

  const { data: offerings = [], isLoading: offeringsLoading } = useQuery<Offering[]>({
    queryKey: ["ams-offerings", offerCalendarId, offerSemesterId, offerLevel],
    queryFn: async () => (await api.get("/courses/offerings/all", {
      params: { calendar_id: offerCalendarId || undefined, semester_id: offerSemesterId || undefined, level: offerLevel || undefined },
    })).data,
    enabled: tab === "offerings",
  });

  const { data: calendars = [] } = useQuery<Calendar[]>({
    queryKey: ["ams-calendars"],
    queryFn: async () => (await api.get("/academic/calendars")).data,
  });

  const { data: offerSemesters = [] } = useQuery<Semester[]>({
    queryKey: ["ams-semesters-for-offer-filter", offerCalendarId],
    queryFn: async () => (await api.get(`/academic/calendars/${offerCalendarId}/semesters`)).data,
    enabled: !!offerCalendarId,
  });

  const { data: createSemesters = [] } = useQuery<Semester[]>({
    queryKey: ["ams-semesters-for-offering", offeringForm.calendar_id],
    queryFn: async () => (await api.get(`/academic/calendars/${offeringForm.calendar_id}/semesters`)).data,
    enabled: !!offeringForm.calendar_id,
  });

  const offeringDepartmentId = isHod ? activeDepartmentId : offeringForm.department_id;
  // Research Course task — a Research Course offering has no pre-assigned
  // instructor at all; the backend derives it per student at registration
  // time from that student's own Major Advisor (never a client-chosen
  // faculty for the whole offering). `is_research` is the same authoritative
  // flag already shown in the Course Management table, never a name/code
  // guess.
  const isResearchOffering = !!courses.find((c) => c.id === offeringForm.course_id)?.is_research;
  const isUgOffering = courses.find((c) => c.id === offeringForm.course_id)?.program_level === "UG";
  const { data: ugProgrammes = [] } = useQuery<{ id: string; name: string }[]>({
    queryKey: ["ug-programmes"], queryFn: async () => (await api.get("/ug/programmes")).data, enabled: showOfferingCreate && isUgOffering,
  });
  const { data: facultyUsers = [] } = useQuery<FacultyUser[]>({
    // Candidates are exactly the users holding a FACULTY role assignment in the
    // offering's department, filtered by the backend (GET /auth/users?role=faculty
    // is assignment-based) — no client-side role filtering. A HOD is always
    // scoped to their ACTIVE department server-side regardless of what is sent;
    // Super Admin's candidates follow the department chosen in the form. HOD
    // status alone does not make someone a candidate, and the backend
    // re-validates every selected id when the offering is saved.
    queryKey: ["ams-faculty-candidates", offeringDepartmentId],
    queryFn: async () => (await api.get("/auth/users", { params: { role: "faculty", department_id: offeringDepartmentId } })).data,
    enabled: showOfferingCreate && !!offeringDepartmentId,
  });

  // Faculty of ANY department: server-side name search (2+ letters), only while the checkbox is ticked (it is cleared when the Create or Edit modal closes).
  const otherSearch = facultySearch.trim();
  const { data: otherFacultyAll = [] } = useQuery<{ id: string; full_name: string; departments: string[] }[]>({
    queryKey: ["ams-faculty-other-departments", otherSearch],
    queryFn: async () => (await api.get("/courses/offerings/faculty-candidates", { params: { search: otherSearch } })).data,
    enabled: otherDepts && otherSearch.length >= 2,                      // the flag is reset whenever either modal closes
  });
  const otherFaculty: FacultyUser[] = useMemo(
    () => otherFacultyAll.map((f) => ({ id: f.id, full_name: f.full_name, designation: null, departments: f.departments })),
    [otherFacultyAll],
  );

  const filteredFaculty = useMemo(() => {
    const q = facultySearch.trim().toLowerCase();
    if (otherDepts) return otherFaculty.filter((f) => !selectedFaculty.some((s) => s.id === f.id));
    return facultyUsers
      .filter((f) => !selectedFaculty.some((s) => s.id === f.id))
      .filter((f) => !q || f.full_name.toLowerCase().includes(q));
  }, [facultyUsers, facultySearch, selectedFaculty, otherDepts, otherFaculty]);

  // ── Course Management mutations ──────────────────────────────────────────

  const createCourse = useMutation({
    mutationFn: (d: typeof form) => api.post("/courses", {
      ...d, credit_theory: parseInt(d.credit_theory), credit_practical: parseInt(d.credit_practical),
      category: d.category || null, credit_type: d.credit_type || null,
      department_id: d.department_id || null,
      // NCC applies only to a UG non-credit course (the backend rejects it otherwise), so it is cleared for any other combination.
      is_ncc: d.program_level === "UG" && d.credit_type === "non_credit" && d.is_ncc,
    }),
    onSuccess: () => { toast.success("Course created."); qc.invalidateQueries({ queryKey: ["ams-courses"] }); closeCourseModal(); },
    onError: (e: unknown) => toast.error((e as {response?:{data?:{detail?:string}}})?.response?.data?.detail ?? "Failed."),
  });

  const updateCourse = useMutation({
    mutationFn: (d: typeof form) => api.put(`/courses/${editCourse?.id}`, {
      ...d, credit_theory: parseInt(d.credit_theory), credit_practical: parseInt(d.credit_practical),
      category: d.category || null, credit_type: d.credit_type || null,
      department_id: d.department_id || null,
      // NCC applies only to a UG non-credit course (the backend rejects it otherwise), so it is cleared for any other combination.
      is_ncc: d.program_level === "UG" && d.credit_type === "non_credit" && d.is_ncc,
    }),
    onSuccess: () => { toast.success("Course updated."); qc.invalidateQueries({ queryKey: ["ams-courses"] }); closeCourseModal(); },
    onError: (e: unknown) => toast.error((e as {response?:{data?:{detail?:string}}})?.response?.data?.detail ?? "Failed to update course."),
  });

  const deleteCourse = useMutation({
    mutationFn: (id: string) => api.delete(`/courses/${id}`),
    onSuccess: () => { toast.success("Course deleted."); qc.invalidateQueries({ queryKey: ["ams-courses"] }); },
    onError: (e: unknown) => toast.error((e as {response?:{data?:{detail?:string}}})?.response?.data?.detail ?? "Failed to delete course."),
  });

  function openCreate() {
    setEditCourse(null);
    setForm({ ...EMPTY_COURSE_FORM, department_id: isHod ? (activeDepartmentId ?? "") : "" });
    setShowCreate(true);
  }
  function openEdit(c: Course) {
    setEditCourse(c);
    setForm({
      course_number: c.course_number, title: c.title,
      credit_theory: String(c.credit_theory ?? 0), credit_practical: String(c.credit_practical ?? 0),
      program_level: c.program_level, category: c.category ?? "", credit_type: c.credit_type ?? "",
      status: c.status, department_id: c.department_id ?? "", is_ncc: !!c.is_ncc,
    });
    setShowCreate(true);
  }
  function closeCourseModal() { setShowCreate(false); setEditCourse(null); setForm(EMPTY_COURSE_FORM); }

  // ── Offer Course mutations ───────────────────────────────────────────────

  const createOffering = useMutation({
    mutationFn: () => api.post("/courses/offerings", {
      calendar_id: offeringForm.calendar_id,
      ...(isUgOffering ? { professional_year: parseInt(ugYear, 10), ug_program_id: ugProgramId } : { semester_id: offeringForm.semester_id }),
      course_id: offeringForm.course_id,
      department_id: isHod ? activeDepartmentId : offeringForm.department_id,
      max_enrollment: parseInt(offeringForm.max_enrollment),
      section: offeringForm.section || null,
      faculty_ids: isResearchOffering ? [] : selectedFaculty.map((f) => f.id),
      leader_id: isResearchOffering ? null : leaderId,
      allow_other_departments: otherDepts,
      research_assignment_type: isResearchOffering ? offeringForm.research_assignment_type : null,
    }),
    onSuccess: () => {
      toast.success("Offering created.");
      qc.invalidateQueries({ queryKey: ["ams-offerings"] });
      closeOfferingModal();
    },
    onError: (e: unknown) => toast.error((e as {response?:{data?:{detail?:string}}})?.response?.data?.detail ?? "Failed to create offering."),
  });

  const setOfferingStatus = useMutation({
    mutationFn: ({ id, status }: { id: string; status: string }) =>
      api.patch(`/courses/offerings/${id}/status?status=${status}`),
    onSuccess: (res, { status }) => {
      const en = (res.data as { enrolment?: { eligible: number; enrolled_now: number; already_enrolled: number } })?.enrolment;
      toast.success(en ? `Offering published — ${en.enrolled_now} student(s) enrolled automatically (${en.eligible} eligible, ${en.already_enrolled} already enrolled).` : status === "published" ? "Offering published — students can now enroll." : status === "closed" ? "Offering removed." : "Offering updated.");
      qc.invalidateQueries({ queryKey: ["ams-offerings"] });
    },
    onError: (e: unknown) => toast.error((e as {response?:{data?:{detail?:string}}})?.response?.data?.detail ?? "Failed."),
  });

  // Permanently deletes a REMOVED (closed) offering; the server refuses (409) when enrolments, gradesheets or results still reference it.
  const deleteOffering = useMutation({
    mutationFn: (id: string) => api.delete(`/courses/offerings/${id}`),
    onSuccess: () => { toast.success("Offering deleted."); qc.invalidateQueries({ queryKey: ["ams-offerings"] }); },
    onError: (e: unknown) => toast.error((e as {response?:{data?:{detail?:string}}})?.response?.data?.detail ?? "Could not delete the offering."),
  });

  // Complete Offered Course Editing task (this revision, extends the
  // earlier max_enrollment/section/practical_group-only version) —
  // HOD/Super Admin editing of OFFERING-SPECIFIC fields: Academic Year,
  // Semester, Assigned Faculty, Max Enrollment, Section, Practical Group,
  // and — for a Research Course offering only — its Research Assignment
  // strategy. Course master details (name/code/category/credits) are
  // intentionally NOT part of this form — those remain Course Management's
  // job, above. `canManage` (used to show this button) is the same
  // HOD-or-Super-Admin gate already used for every other offering action on
  // this page; the backend's own `update_offering` independently
  // re-verifies department ownership from the offering's real, stored
  // department, never trusting anything this form sends — Department
  // itself is never editable here at all (no field for it exists).
  const [editOffering, setEditOffering] = useState<Offering | null>(null);
  const [offeringEditForm, setOfferingEditForm] = useState({
    calendar_id: "", semester_id: "", max_enrollment: "60", section: "", practical_group: "", research_assignment_type: "",
  });
  // Reuses the SAME selectedFaculty/leaderId/facultySearch/facultyOpen state
  // the Create Offering form above uses — only one of the two modals is ever
  // open at a time, so sharing this UI state (rather than duplicating it) is
  // safe and consistent with this file's existing economy of state.

  function openOfferingEdit(o: Offering) {
    setEditOffering(o);
    setOfferingEditForm({
      calendar_id: o.calendar_id, semester_id: o.semester_id,
      max_enrollment: String(o.max_enrollment ?? 60), section: o.section ?? "", practical_group: o.practical_group ?? "",
      research_assignment_type: o.research_assignment_type ?? "",
    });
    setSelectedFaculty(o.faculty.map((f) => ({ id: f.id, name: f.name ?? "" })));
    setLeaderId(o.faculty.find((f) => f.is_leader)?.id ?? "");
    setFacultySearch(""); setFacultyOpen(false);
  }
  function closeOfferingEdit() {
    setEditOffering(null);
    setSelectedFaculty([]); setLeaderId(""); setFacultySearch(""); setOtherDepts(false);
  }

  const { data: editSemesters = [] } = useQuery<Semester[]>({
    queryKey: ["ams-semesters-for-offering-edit", offeringEditForm.calendar_id],
    queryFn: async () => (await api.get(`/academic/calendars/${offeringEditForm.calendar_id}/semesters`)).data,
    enabled: !!editOffering && !!offeringEditForm.calendar_id,
  });

  // Faculty candidates for the offering's OWN (immutable) department — the
  // same assignment-based GET /auth/users?role=faculty&department_id=
  // endpoint the Create Offering form already uses, scoped here to
  // `editOffering.department_id` rather than the create form's department
  // choice (the two modals are never open together, but keeping separate
  // query keys/results avoids any stale-data flash between them).
  const { data: editFacultyUsers = [] } = useQuery<FacultyUser[]>({
    queryKey: ["ams-faculty-candidates-edit", editOffering?.department_id],
    queryFn: async () => (await api.get("/auth/users", { params: { role: "faculty", department_id: editOffering?.department_id } })).data,
    enabled: !!editOffering?.department_id,
  });
  const filteredEditFaculty = useMemo(() => {
    const q = facultySearch.trim().toLowerCase();
    if (otherDepts) return otherFaculty.filter((f) => !selectedFaculty.some((s) => s.id === f.id));
    return editFacultyUsers
      .filter((f) => !selectedFaculty.some((s) => s.id === f.id))
      .filter((f) => !q || f.full_name.toLowerCase().includes(q));
  }, [editFacultyUsers, facultySearch, selectedFaculty, otherDepts, otherFaculty]);

  const isEditResearchOffering = !!editOffering?.is_research;

  const syncUg = useMutation({
    mutationFn: (id: string) => api.post(`/ug/offerings/${id}/sync-enrollments`),
    onSuccess: (res) => { const d = res.data as { eligible: number; enrolled_now: number; already_enrolled: number }; toast.success(`Students synced: ${d.enrolled_now} newly enrolled, ${d.already_enrolled} already enrolled (${d.eligible} eligible).`); qc.invalidateQueries({ queryKey: ["ams-offerings"] }); },
    onError: (e: unknown) => toast.error((e as {response?:{data?:{detail?:string}}})?.response?.data?.detail ?? "Failed to sync students."),
  });

  const updateOffering = useMutation({
    mutationFn: () => api.patch(`/courses/offerings/${editOffering!.id}`, {
      ...(editOffering?.professional_year ? {} : { semester_id: offeringEditForm.semester_id }),
      max_enrollment: parseInt(offeringEditForm.max_enrollment, 10),
      section: offeringEditForm.section || null,
      practical_group: offeringEditForm.practical_group || null,
      research_assignment_type: isEditResearchOffering ? offeringEditForm.research_assignment_type : null,
      faculty_ids: isEditResearchOffering ? [] : selectedFaculty.map((f) => f.id),
      leader_id: isEditResearchOffering ? null : (leaderId || null),
      allow_other_departments: otherDepts,
    }),
    onSuccess: () => {
      toast.success("Offering updated.");
      qc.invalidateQueries({ queryKey: ["ams-offerings"] });
      closeOfferingEdit();
    },
    onError: (e: unknown) => toast.error((e as { response?: { data?: { detail?: string } } })?.response?.data?.detail ?? "Failed to update offering."),
  });

  function closeOfferingModal() {
    setShowOfferingCreate(false);
    setOtherDepts(false);
    setOfferingForm({ calendar_id: "", semester_id: "", course_id: "", section: "", max_enrollment: "60", department_id: "", research_assignment_type: "" });
    setUgProgramId(""); setUgYear("");
    setSelectedFaculty([]); setLeaderId(""); setFacultySearch("");
  }

  async function openOfferingDetail(offeringId: string) {
    try {
      const res = await api.get(`/courses/offerings/${offeringId}`);
      setSelectedOffering(res.data);
    } catch {
      toast.error("Failed to load offering.");
    }
  }

  function addFaculty(f: FacultyUser) {
    if (selectedFaculty.length >= MAX_OFFERING_FACULTY) { toast.error(`At most ${MAX_OFFERING_FACULTY} faculty may be assigned.`); return; }
    setSelectedFaculty((s) => [...s, { id: f.id, name: f.full_name, dept: f.departments?.join(", ") }]);
    if (!leaderId) setLeaderId(f.id);
    setFacultySearch("");
  }
  function removeFaculty(id: string) {
    setSelectedFaculty((s) => s.filter((f) => f.id !== id));
    if (leaderId === id) setLeaderId("");
  }

  const filteredCourses = courses.filter((c) =>
    (!levelFilter || c.program_level === levelFilter) &&
    (!creditTypeFilter || c.credit_type === creditTypeFilter) &&      // a course with no Credit Type is shown only under "All"
    (!categoryFilter || c.category === categoryFilter) &&             // a course with no Course Type is shown only under "All"
    (!search || c.course_number.toLowerCase().includes(search.toLowerCase()) || c.title.toLowerCase().includes(search.toLowerCase()))
  );

  const canManage = isAdmin; // ADMIN_ROLES already includes "hod" — see lib/utils.ts

  // Student/Faculty module-cleanup task (this revision) — the generic Course
  // Catalogue is not a confirmed Student module (the sidebar link is already
  // removed); this page-level guard covers a Student navigating here
  // directly by URL, mirroring the existing role-guard convention already
  // used elsewhere in this codebase (see `course-request/page.tsx`'s
  // `if (!isFacultyLike) return ...`). All hooks above still run
  // unconditionally regardless of role — only the rendered output differs.
  // Backend `GET /courses`/`GET /courses/offerings/all` are untouched.
  if (role === "student") {
    return <div className="p-6 max-w-3xl mx-auto text-gray-600">This page is not available for your role. Use Course Registration or My Courses instead.</div>;
  }

  return (
    <div className="p-6 w-full">
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-3xl font-bold text-gray-900 flex items-center gap-2"><BookOpen size={24} className="text-[#0D6E6E]" />{tab === "courses" ? "Course Management" : "Offer Course"}</h1>
          <p className="text-gray-700 text-base mt-1">
            {tab === "courses" ? "Course catalog and credit structures" : "Offer courses for masters and PhD degree programme"}
          </p>
        </div>
        {canManage && tab === "courses" && (
          <div className="flex items-center gap-2">
            <button onClick={() => setShowBulkUpload(true)}
              className="flex items-center gap-2 px-4 py-2.5 border border-[#0D6E6E] text-[#0D6E6E] rounded-xl font-semibold text-base hover:bg-[#E6F4F4]">
              <Upload size={16} /> Bulk Upload
            </button>
            <button onClick={openCreate}
              className="flex items-center gap-2 px-4 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-semibold text-base hover:bg-[#178F8F]">
              <Plus size={16} /> Add Course
            </button>
          </div>
        )}
        {canManage && tab === "offerings" && (
          <button onClick={() => setShowOfferingCreate(true)}
            className="flex items-center gap-2 px-4 py-2.5 bg-[#0D6E6E] text-white rounded-xl font-semibold text-base hover:bg-[#178F8F]">
            <Plus size={16} /> Click to Offer Course
          </button>
        )}
      </div>

      {/* Tabs */}
      <div className="flex gap-2 mb-5">
        {(["courses","offerings"] as const).map((t) => (
          <button key={t} onClick={() => setTab(t)}
            className={`px-4 py-2 rounded-xl text-sm font-semibold transition-colors ${tab === t ? "bg-[#0D6E6E] text-white" : "text-gray-600 hover:bg-gray-100"}`}>
            {t === "courses" ? "Course Management" : "Offer Course"}
          </button>
        ))}
      </div>

      {/* ── Course Management ─────────────────────────────────────────────── */}
      {tab === "courses" && (
        <>
          <div className="flex flex-wrap gap-3 mb-4">
            <div className="relative flex-1 max-w-xs">
              <Search size={15} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-600" />
              <input value={search} onChange={(e) => setSearch(e.target.value)} placeholder="Search courses…"
                className="w-full pl-9 pr-4 py-2.5 border border-gray-200 rounded-xl text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
            </div>
            <select value={levelFilter} onChange={(e) => setLevelFilter(e.target.value)}
              className="border border-gray-200 rounded-xl px-3 py-2.5 text-base focus:outline-none">
              <option value="">All Programmes</option>
              {LEVELS.map((l) => <option key={l} value={l}>{levelLabel(l)}</option>)}
            </select>
            <select value={creditTypeFilter} onChange={(e) => setCreditTypeFilter(e.target.value)} aria-label="Filter by Credit Type"
              className="border border-gray-200 rounded-xl px-3 py-2.5 text-base focus:outline-none">
              <option value="">All Credit Types</option>
              {CREDIT_TYPE_OPTIONS.map((v) => <option key={v} value={v}>{CREDIT_TYPE_LABELS[v]}</option>)}
            </select>
            <select value={categoryFilter} onChange={(e) => setCategoryFilter(e.target.value)} aria-label="Filter by Course Type"
              className="border border-gray-200 rounded-xl px-3 py-2.5 text-base focus:outline-none">
              <option value="">All Course Types</option>
              {CATEGORY_OPTIONS.map((v) => <option key={v} value={v}>{COURSE_CATEGORY_LABELS[v]}</option>)}
            </select>
          </div>

          <div className="bg-white rounded-2xl border border-gray-200 overflow-auto max-h-[65vh]">
            {isLoading ? (
              <div className="flex items-center justify-center py-16 text-gray-600"><Loader2 className="animate-spin mr-2" />Loading…</div>
            ) : filteredCourses.length === 0 ? (
              <div className="text-center py-16 text-gray-600"><BookOpen size={40} className="mx-auto mb-3 opacity-30" /><p>No courses found.</p></div>
            ) : (
              <table className="w-full text-sm min-w-[1000px]">
                <thead className="bg-gray-50 border-b border-gray-200 sticky top-0 z-10">
                  <tr>{["Sl No", "Course College", "Course Number", "Course Title", "Programme", "Credit", "Credit Type", "Course Type", ...(canManage ? ["Action"] : [])].map((h) => (
                    <th key={h} className="text-left px-4 py-3 font-semibold text-gray-700 whitespace-nowrap">{h}</th>
                  ))}</tr>
                </thead>
                <tbody>
                  {filteredCourses.map((c, i) => (
                    <tr key={c.id} className={i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                      <td className="px-4 py-3 text-gray-600">{i + 1}</td>
                      <td className="px-4 py-3 text-gray-600">{c.college_name ?? "—"}</td>
                      <td className="px-4 py-3 font-mono font-bold text-[#0D6E6E] whitespace-nowrap">{c.course_number}</td>
                      <td className="px-4 py-3 font-medium text-gray-900 max-w-xs truncate">{c.title}</td>
                      <td className="px-4 py-3"><span className="px-2 py-0.5 bg-blue-50 text-blue-700 rounded text-sm font-semibold">{levelLabel(c.program_level)}</span></td>
                      <td className="px-4 py-3"><span className="font-mono text-sm bg-[#E6F4F4] text-[#0D6E6E] px-2 py-0.5 rounded">{c.credit_structure}</span></td>
                      <td className="px-4 py-3 text-gray-600">{c.credit_type ? CREDIT_TYPE_LABELS[c.credit_type] : "—"}{c.is_ncc && <span className="ml-2 px-2 py-0.5 bg-amber-50 text-amber-800 rounded text-xs font-semibold" title="National Cadet Corps (non-credit, S / US)">NCC</span>}</td>
                      <td className="px-4 py-3 text-gray-600">{c.category ? COURSE_CATEGORY_LABELS[c.category] : "—"}</td>
                      {canManage && (
                        <td className="px-4 py-3">
                          <div className="flex gap-1.5">
                            <button onClick={() => openEdit(c)} className="p-1.5 text-gray-600 hover:bg-gray-100 rounded-lg" title="Update"><Pencil size={15} /></button>
                            <button onClick={() => setConfirm({
                              action: () => deleteCourse.mutate(c.id),
                              title: "Delete Course", message: `Delete ${c.course_number} — ${c.title}? This cannot be undone.`,
                              confirmLabel: "Yes, Delete", confirmClassName: "bg-red-600 hover:bg-red-700 text-white",
                            })} className="p-1.5 text-red-500 hover:bg-red-50 rounded-lg" title="Delete"><Trash2 size={15} /></button>
                          </div>
                        </td>
                      )}
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </>
      )}

      {/* Bulk Course Upload modal — course-code duplicate-detection fix
          (this revision): a DEDICATED component (not the shared
          UserBulkUploadModal), since course upload now has a warning/
          confirmation step the Faculty/User bulk uploads don't need. */}
      {showBulkUpload && (
        <CourseBulkUploadModal
          uploadUrl="/courses/bulk-upload"
          templateUrl="/courses/bulk-upload/template"
          templateFilename="ams_courses_bulk_upload_template.xlsx"
          description={
            <>Upload an <span className="font-semibold">.xlsx</span> or <span className="font-semibold">.csv</span> file with columns:
              Course Number, Course Title, Programme (UG/PG/PhD, required), Course Type, Credit Type, Theory Credit, Practical Credit, Status, Department.
              {isHod ? " Department must match your own department." : " Department is matched by its exact existing code."} Course codes no
              longer need to be unique — the same code may repeat, including within the same department, as long as the titles differ.
              Use <span className="font-semibold">Download Template</span> below to get the exact format.</>
          }
          onClose={() => setShowBulkUpload(false)}
          onSuccess={(count) => {
            toast.success(`${count} course${count === 1 ? "" : "s"} created successfully.`);
            qc.invalidateQueries({ queryKey: ["ams-courses"] });
            setShowBulkUpload(false);
          }}
        />
      )}

      {/* Add/Edit Course Modal */}
      {showCreate && (
        <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-md p-6 max-h-[90vh] overflow-y-auto">
            <h3 className="text-xl font-bold mb-4">{editCourse ? "Update Course" : "Add New Course"}</h3>
            <div className="space-y-3">
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Course Number *</label>
                <input value={form.course_number} onChange={(e) => setForm((f) => ({ ...f, course_number: e.target.value }))} placeholder="AGR101"
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
              </div>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Course Title *</label>
                <input value={form.title} onChange={(e) => setForm((f) => ({ ...f, title: e.target.value }))} placeholder="Principles of Agronomy"
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
              </div>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Programme *</label>
                <div className="flex gap-2">
                  {LEVELS.map((l) => (
                    <button key={l} type="button" onClick={() => setForm((f) => ({ ...f, program_level: l }))}
                      className={`flex-1 py-2 rounded-xl text-sm font-semibold border-2 transition-all ${form.program_level === l ? "border-[#0D6E6E] bg-[#0D6E6E] text-white" : "border-gray-200 text-gray-600"}`}>
                      {levelLabel(l)}
                    </button>
                  ))}
                </div>
              </div>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Course Type</label>
                <select value={form.category} onChange={(e) => setForm((f) => ({ ...f, category: e.target.value }))}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                  <option value="">Select…</option>
                  {CATEGORY_OPTIONS.map((c) => <option key={c} value={c}>{COURSE_CATEGORY_LABELS[c]}</option>)}
                </select>
              </div>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Credit Type</label>
                <select value={form.credit_type} onChange={(e) => setForm((f) => ({ ...f, credit_type: e.target.value }))}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                  <option value="">Select…</option>
                  {CREDIT_TYPE_OPTIONS.map((c) => <option key={c} value={c}>{CREDIT_TYPE_LABELS[c]}</option>)}
                </select>
              </div>
              {form.program_level === "UG" && form.credit_type === "non_credit" && (
                <label className="flex items-center gap-2 text-base font-semibold text-gray-700">
                  <input type="checkbox" checked={form.is_ncc} onChange={(e) => setForm((f) => ({ ...f, is_ncc: e.target.checked }))} className="w-4 h-4 accent-[#0D6E6E]" />
                  NCC course <span className="text-sm font-normal text-gray-500">(National Cadet Corps — graded S / US; must be cleared before the internship)</span>
                </label>
              )}
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Theory Credit</label>
                  <input type="number" min={0} value={form.credit_theory}
                    onChange={(e) => setForm((f) => ({ ...f, credit_theory: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Practical Credit</label>
                  <input type="number" min={0} value={form.credit_practical}
                    onChange={(e) => setForm((f) => ({ ...f, credit_practical: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
              </div>
              {/* Course-credit task (confirmed requirement): no fixed
                  theory+practical whitelist — Super Admin/HOD may enter any
                  non-negative values; this is a live total, not a list of
                  "supported" combinations. */}
              <p className="text-sm text-gray-600">Total Credit: <span className="font-bold text-[#0D6E6E]">{(parseInt(form.credit_theory) || 0) + (parseInt(form.credit_practical) || 0)}</span> ({form.credit_theory || 0}+{form.credit_practical || 0})</p>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Status</label>
                <div className="flex gap-2">
                  {["active","inactive"].map((s) => (
                    <button key={s} type="button" onClick={() => setForm((f) => ({ ...f, status: s }))}
                      className={`flex-1 py-2 rounded-xl text-sm font-semibold border-2 capitalize transition-all ${form.status === s ? "border-[#0D6E6E] bg-[#0D6E6E] text-white" : "border-gray-200 text-gray-600"}`}>
                      {s}
                    </button>
                  ))}
                </div>
              </div>
              {isHod ? (
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Department</label>
                  <p className="text-base text-gray-700 bg-gray-50 border border-gray-200 rounded-xl px-3 py-2">{hodDept?.name ?? "Your department"}</p>
                </div>
              ) : (
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Department</label>
                  <select value={form.department_id} onChange={(e) => setForm((f) => ({ ...f, department_id: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                    <option value="">None</option>
                    {departments.map((d) => <option key={d.id} value={d.id}>{d.name}</option>)}
                  </select>
                </div>
              )}
            </div>
            <div className="flex gap-3 mt-5">
              <button onClick={closeCourseModal} className="flex-1 py-2.5 border border-gray-200 rounded-xl text-base font-medium hover:bg-gray-50">Cancel</button>
              <button
                onClick={() => {
                  if (!form.course_number || !form.title) { toast.error("Course Number and Course Title are required."); return; }
                  if (!form.program_level) { toast.error("Select the Programme (UG, PG or PhD)."); return; }
                  if (editCourse) { updateCourse.mutate(form); } else { createCourse.mutate(form); }
                }}
                disabled={createCourse.isPending || updateCourse.isPending}
                className="flex-1 py-2.5 bg-[#0D6E6E] text-white rounded-xl text-base font-bold hover:bg-[#178F8F] disabled:opacity-60">
                {createCourse.isPending || updateCourse.isPending ? "Saving…" : editCourse ? "Save Changes" : "Create Course"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* ── Offer Course ──────────────────────────────────────────────────── */}
      {tab === "offerings" && (
        <>
          <div className="flex gap-3 mb-4">
            <select value={offerCalendarId} onChange={(e) => { setOfferCalendarId(e.target.value); setOfferSemesterId(""); }}
              className="border border-gray-200 rounded-xl px-3 py-2.5 text-base focus:outline-none">
              <option value="">Select Academic Year…</option>
              {calendars.map((c) => <option key={c.id} value={c.id}>{c.academic_year}</option>)}
            </select>
            <select value={offerSemesterId} onChange={(e) => setOfferSemesterId(e.target.value)} disabled={!offerCalendarId}
              className="border border-gray-200 rounded-xl px-3 py-2.5 text-base focus:outline-none disabled:opacity-50">
              <option value="">Select Semester…</option>
              {offerSemesters.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
            </select>
            <select value={offerLevel} onChange={(e) => setOfferLevel(e.target.value)}
              className="border border-gray-200 rounded-xl px-3 py-2.5 text-base focus:outline-none">
              <option value="">Select Programme…</option>
              {LEVELS.map((l) => <option key={l} value={l}>{levelLabel(l)}</option>)}
            </select>
          </div>

          <div className="bg-white rounded-2xl border border-gray-200 overflow-auto max-h-[65vh]">
            {offeringsLoading ? (
              <div className="flex items-center justify-center py-16 text-gray-600"><Loader2 className="animate-spin mr-2" />Loading…</div>
            ) : offerings.length === 0 ? (
              <div className="text-center py-16 text-gray-600"><BookOpen size={40} className="mx-auto mb-3 opacity-30" /><p>No offerings found for this filter.</p></div>
            ) : (
              <table className="w-full text-sm min-w-[900px]">
                <thead className="bg-gray-50 border-b border-gray-200 sticky top-0 z-10">
                  <tr>{["Sl No", "Course Number", "Course Title", "Semester", "Credit", "Credit Type", "Research", "Status", "Action"].map((h) => (
                    <th key={h} className="text-left px-4 py-3 font-semibold text-gray-700 whitespace-nowrap">{h}</th>
                  ))}</tr>
                </thead>
                <tbody>
                  {offerings.map((o, i) => (
                    <tr key={o.id} className={i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                      <td className="px-4 py-3 text-gray-600">{i + 1}</td>
                      <td className="px-4 py-3 font-mono font-bold text-[#0D6E6E] whitespace-nowrap">{o.course_number}</td>
                      <td className="px-4 py-3 max-w-xs truncate">{o.course_title}{o.program_level && (<span className="ml-2 px-2 py-0.5 bg-blue-50 text-blue-700 rounded text-xs font-semibold">{levelLabel(o.program_level)}</span>)}</td>
                      <td className="px-4 py-3 text-gray-600 whitespace-nowrap">{o.professional_year ? UG_YEAR_LABELS[o.professional_year] : (o.semester_name ?? "—")}</td>
                      <td className="px-4 py-3 font-mono text-sm">{o.credit_structure}</td>
                      <td className="px-4 py-3 text-gray-600">{o.credit_type ? CREDIT_TYPE_LABELS[o.credit_type] : "—"}</td>
                      <td className="px-4 py-3">
                        {o.is_research ? (
                          <div>
                            <span className="text-green-600 font-semibold">Yes</span>
                            <p className="text-xs text-gray-500">{researchAssignmentTypeLabel(o.research_assignment_type)}</p>
                          </div>
                        ) : <span className="text-gray-400">No</span>}
                      </td>
                      <td className="px-4 py-3"><span className={`px-2 py-0.5 rounded-full text-sm font-semibold ${STATUS_COLOR[o.status] ?? "bg-gray-100"}`}>{o.status}</span></td>
                      <td className="px-4 py-3">
                        <div className="flex items-center gap-2">
                          <button onClick={() => openOfferingDetail(o.id)}
                            className="text-sm font-semibold text-[#0D6E6E] hover:underline">View Details</button>
                          {canManage && o.status === "closed" && (
                            <button onClick={() => setConfirm({
                              action: () => deleteOffering.mutate(o.id),
                              title: "Delete Offering", message: `Permanently delete ${o.course_number} — ${o.course_title}? This cannot be undone. It is refused if students are enrolled or grades exist.`,
                              confirmLabel: "Yes, Delete", confirmClassName: "bg-red-600 hover:bg-red-700 text-white",
                            })} className="flex items-center gap-1 text-sm font-semibold text-red-600 hover:underline"><Trash2 size={12} /> Delete</button>
                          )}
                          {canManage && o.status !== "closed" && (
                            <>
                              <button onClick={() => openOfferingEdit(o)} className="p-1.5 text-gray-600 hover:bg-gray-100 rounded-lg" title="Edit offering details"><Pencil size={14} /></button>
                              {o.status === "published" && o.professional_year && (
                                <button onClick={() => syncUg.mutate(o.id)} disabled={syncUg.isPending}
                                  className="text-sm font-semibold text-[#0D6E6E] hover:underline">Sync students</button>
                              )}
                              {o.status === "draft" && (
                                <button onClick={() => setOfferingStatus.mutate({ id: o.id, status: "published" })}
                                  className="flex items-center gap-1 text-sm font-semibold text-green-700 hover:underline"><Globe size={12} /> Publish</button>
                              )}
                              <button onClick={() => setConfirm({
                                action: () => setOfferingStatus.mutate({ id: o.id, status: "closed" }),
                                title: "Remove Offering", message: `Remove ${o.course_number} — ${o.course_title} from this semester? Students will no longer see or be able to register for it.`,
                                confirmLabel: "Yes, Remove", confirmClassName: "bg-red-600 hover:bg-red-700 text-white",
                              })} className="flex items-center gap-1 text-sm font-semibold text-red-600 hover:underline"><EyeOff size={12} /> Remove</button>
                            </>
                          )}
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </>
      )}

      {/* Edit Offering modal (Offered Courses edit task) — OFFERING-SPECIFIC
          fields only; course master details are not editable here at all. */}
      {editOffering && (
        <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-lg p-6 max-h-[90vh] overflow-y-auto">
            <h3 className="text-xl font-bold mb-1">Edit Offering</h3>
            <p className="text-sm text-gray-600 mb-1">{editOffering.course_number} — {editOffering.course_title}</p>
            <p className="text-xs text-gray-500 mb-4">Only this offering's own details can be changed here. Course details (name, code, type, credits) are managed from Course Management.</p>
            <div className="space-y-3">
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Academic Year</label>
                <select value={offeringEditForm.calendar_id}
                  onChange={(e) => setOfferingEditForm((f) => ({ ...f, calendar_id: e.target.value, semester_id: "" }))}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                  <option value="">Select academic year…</option>
                  {calendars.map((c) => <option key={c.id} value={c.id}>{c.academic_year}</option>)}
                </select>
              </div>
              {!editOffering.professional_year && (<div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Semester</label>
                <select value={offeringEditForm.semester_id} onChange={(e) => setOfferingEditForm((f) => ({ ...f, semester_id: e.target.value }))}
                  disabled={!offeringEditForm.calendar_id}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:opacity-50">
                  <option value="">Select semester…</option>
                  {editSemesters.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
                </select>
              </div>)}
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Max Enrollment</label>
                  <input type="number" min={1} value={offeringEditForm.max_enrollment}
                    onChange={(e) => setOfferingEditForm((f) => ({ ...f, max_enrollment: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Section</label>
                  <input value={offeringEditForm.section} onChange={(e) => setOfferingEditForm((f) => ({ ...f, section: e.target.value }))}
                    placeholder="e.g. A / B / C"
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
              </div>
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Practical Group</label>
                <input value={offeringEditForm.practical_group} onChange={(e) => setOfferingEditForm((f) => ({ ...f, practical_group: e.target.value }))}
                  placeholder="e.g. G1 / G2"
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
              </div>

              {isEditResearchOffering ? (
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Research Course Assignment</label>
                  <div className="grid grid-cols-2 gap-2">
                    {(Object.keys(RESEARCH_ASSIGNMENT_TYPE_LABELS) as string[]).map((v) => (
                      <button key={v} type="button" onClick={() => setOfferingEditForm((f) => ({ ...f, research_assignment_type: v }))}
                        className={`py-2 rounded-xl text-sm font-semibold border-2 transition-all ${offeringEditForm.research_assignment_type === v ? "border-[#0D6E6E] bg-[#0D6E6E] text-white" : "border-gray-200 text-gray-600"}`}>
                        {RESEARCH_ASSIGNMENT_TYPE_LABELS[v]}
                      </button>
                    ))}
                  </div>
                  <p className="text-xs text-gray-500 mt-1">
                    Changing this affects future enrollments and examiner assignments only — students already assigned an instructor/examiner under the previous setting are not changed.
                  </p>
                </div>
              ) : (
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">
                    Assigned Faculty ({selectedFaculty.length}/{MAX_OFFERING_FACULTY}) — select 1 to {MAX_OFFERING_FACULTY} and mark exactly one Leader
                  </label>
                  {selectedFaculty.length > 0 && (
                    <div className="space-y-1.5 mb-2">
                      {selectedFaculty.map((f) => (
                        <div key={f.id} className="flex items-center justify-between p-2 bg-gray-50 rounded-lg text-sm">
                          <label className="flex items-center gap-2 cursor-pointer">
                            <input type="radio" name="edit-leader" checked={leaderId === f.id} onChange={() => setLeaderId(f.id)} />
                            <span className="font-medium">{f.name}</span>{f.dept && <span className="text-xs text-gray-500">({f.dept})</span>}
                            {leaderId === f.id && <span className="flex items-center gap-1 text-xs font-semibold text-amber-700"><Crown size={11} /> Leader</span>}
                          </label>
                          <button type="button" onClick={() => removeFaculty(f.id)} className="text-gray-400 hover:text-red-600"><X size={14} /></button>
                        </div>
                      ))}
                    </div>
                  )}
                  <label className="flex items-start gap-2 text-sm text-gray-700 mb-2">
                    <input type="checkbox" className="mt-0.5" checked={otherDepts} onChange={(e) => { setOtherDepts(e.target.checked); setFacultySearch(""); }} />
                    <span>Include faculty from other departments <span className="block text-xs text-gray-500">Use this when the HODs have agreed. Their own HODs are informed by email.</span></span>
                  </label>
                  {selectedFaculty.length < MAX_OFFERING_FACULTY && (
                    <div className="relative">
                      <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
                      <input value={facultySearch} onChange={(e) => setFacultySearch(e.target.value)}
                        onFocus={() => setFacultyOpen(true)}
                        onBlur={() => setTimeout(() => setFacultyOpen(false), 150)}
                        placeholder={otherDepts ? "Type at least 2 letters to search faculty of all departments…" : "Click to browse or search faculty…"}
                        className="w-full pl-8 pr-3 py-2 border border-gray-300 rounded-xl text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                      {facultyOpen && (
                        <div className="mt-1 border border-gray-200 rounded-xl max-h-48 overflow-y-auto absolute z-10 bg-white w-full shadow-lg">
                          {filteredEditFaculty.length === 0 ? (
                            <p className="text-sm text-gray-500 p-2">{otherDepts ? (otherSearch.length < 2 ? "Type at least 2 letters of the name." : "No matching faculty.") : editFacultyUsers.length === 0 ? "No faculty found in this department." : "No matching faculty."}</p>
                          ) : filteredEditFaculty.slice(0, 20).map((f) => (
                            <button key={f.id} type="button" onMouseDown={(e) => e.preventDefault()} onClick={() => { addFaculty(f); setFacultyOpen(false); }}
                              className="w-full flex items-center justify-between text-left px-3 py-2 text-sm hover:bg-[#E6F4F4]">
                              <span>{f.full_name}{f.departments?.length ? ` — ${f.departments.join(", ")}` : f.designation ? ` — ${f.designation}` : ""}</span>
                              <UserPlus size={13} className="text-[#0D6E6E]" />
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              )}
            </div>
            <div className="flex gap-3 mt-5">
              <button onClick={closeOfferingEdit} className="flex-1 py-2.5 border border-gray-200 rounded-xl text-base font-medium hover:bg-gray-50">Cancel</button>
              <button onClick={() => {
                  if (!offeringEditForm.calendar_id || (!editOffering.professional_year && !offeringEditForm.semester_id)) { toast.error("Academic year and semester are required."); return; }
                  if (!offeringEditForm.max_enrollment || parseInt(offeringEditForm.max_enrollment, 10) <= 0) { toast.error("Max Enrollment must be a positive number."); return; }
                  if (isEditResearchOffering) {
                    if (!offeringEditForm.research_assignment_type) { toast.error("Select a Research Course Assignment strategy."); return; }
                  } else {
                    if (selectedFaculty.length === 0) { toast.error("Select at least 1 faculty member."); return; }
                    if (!leaderId) { toast.error("Mark exactly one faculty member as Leader."); return; }
                  }
                  updateOffering.mutate();
                }}
                disabled={updateOffering.isPending} className="flex-1 py-2.5 bg-[#0D6E6E] text-white rounded-xl text-base font-bold hover:bg-[#178F8F] disabled:opacity-60">
                {updateOffering.isPending ? "Saving…" : "Save Changes"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Create Offering Modal */}
      {showOfferingCreate && (
        <div className="fixed inset-0 bg-black/40 z-50 flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-lg p-6 max-h-[90vh] overflow-y-auto">
            <h3 className="text-xl font-bold mb-1">Offer Course</h3>
            <p className="text-sm text-gray-600 mb-4">Offer courses for masters and PhD degree programme.</p>
            <div className="space-y-3">
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Academic Year *</label>
                <select value={offeringForm.calendar_id} onChange={(e) => setOfferingForm((f) => ({ ...f, calendar_id: e.target.value, semester_id: "" }))}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                  <option value="">Select academic year…</option>
                  {calendars.map((c) => <option key={c.id} value={c.id}>{c.academic_year}</option>)}
                </select>
              </div>
              {!isUgOffering && (<div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Semester *</label>
                <select value={offeringForm.semester_id} onChange={(e) => setOfferingForm((f) => ({ ...f, semester_id: e.target.value }))}
                  disabled={!offeringForm.calendar_id}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E] disabled:opacity-50">
                  <option value="">Select semester…</option>
                  {createSemesters.map((s) => <option key={s.id} value={s.id}>{s.name}</option>)}
                </select>
              </div>)}
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">Course *</label>
                <select value={offeringForm.course_id} onChange={(e) => setOfferingForm((f) => ({ ...f, course_id: e.target.value }))}
                  className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                  <option value="">Select course…</option>
                  {courses.map((c) => <option key={c.id} value={c.id}>{c.course_number} — {c.title} — {levelLabel(c.program_level)}{c.is_research ? " (Research)" : ""}</option>)}
                </select>
              </div>
              {isUgOffering && (
                <>
                  <div>
                    <label className="block text-base font-semibold text-gray-700 mb-1">UG Programme *</label>
                    <select value={ugProgramId} onChange={(e) => setUgProgramId(e.target.value)}
                      className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                      <option value="">Select UG programme…</option>
                      {ugProgrammes.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
                    </select>
                  </div>
                  <div>
                    <label className="block text-base font-semibold text-gray-700 mb-1">Professional Year *</label>
                    <select value={ugYear} onChange={(e) => setUgYear(e.target.value)}
                      className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                      <option value="">Select professional year…</option>
                      {[1, 2, 3, 4].map((y) => <option key={y} value={y}>{UG_YEAR_LABELS[y]}</option>)}
                    </select>
                  </div>
                </>
              )}
              {isHod ? (
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Department</label>
                  <p className="text-base text-gray-700 bg-gray-50 border border-gray-200 rounded-xl px-3 py-2">{hodDept?.name ?? "Your department"}</p>
                </div>
              ) : (
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Department *</label>
                  <select value={offeringForm.department_id} onChange={(e) => { setOfferingForm((f) => ({ ...f, department_id: e.target.value })); setSelectedFaculty([]); setLeaderId(""); }}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]">
                    <option value="">Select department…</option>
                    {departments.map((d) => <option key={d.id} value={d.id}>{d.name}</option>)}
                  </select>
                </div>
              )}
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Max Seats</label>
                  <input type="number" min={1} value={offeringForm.max_enrollment}
                    onChange={(e) => setOfferingForm((f) => ({ ...f, max_enrollment: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Section (optional)</label>
                  <input placeholder="e.g. A, B" value={offeringForm.section}
                    onChange={(e) => setOfferingForm((f) => ({ ...f, section: e.target.value }))}
                    className="w-full border border-gray-300 rounded-xl px-3 py-2 text-base focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                </div>
              </div>

              {/* Research Course task — no faculty picker at all for a Research
                  Course offering: the instructor is determined individually
                  per student at registration time, never pre-assigned to the
                  whole offering. Research Course Assignment Strategy task
                  (this revision) — HOD/Super Admin must choose WHICH per-
                  student party is resolved: the existing Major Advisor
                  behavior, or the student's thesis External Examiner. This
                  is an OFFERING-level choice (not stored on the Course), so
                  the same Research course may be offered elsewhere with the
                  other strategy. */}
              {isResearchOffering ? (
                <div>
                  <label className="block text-base font-semibold text-gray-700 mb-1">Research Course Assignment *</label>
                  <div className="grid grid-cols-2 gap-2 mb-2">
                    {(Object.keys(RESEARCH_ASSIGNMENT_TYPE_LABELS) as string[]).map((v) => (
                      <button key={v} type="button" onClick={() => setOfferingForm((f) => ({ ...f, research_assignment_type: v }))}
                        className={`py-2 rounded-xl text-sm font-semibold border-2 transition-all ${offeringForm.research_assignment_type === v ? "border-[#0D6E6E] bg-[#0D6E6E] text-white" : "border-gray-200 text-gray-600"}`}>
                        {RESEARCH_ASSIGNMENT_TYPE_LABELS[v]}
                      </button>
                    ))}
                  </div>
                  <div className="rounded-xl bg-[#E6F4F4] border border-[#0D6E6E]/20 px-3 py-2.5 text-sm text-[#0D6E6E]">
                    {offeringForm.research_assignment_type === "external_examiner"
                      ? "Each enrolled student's own selected thesis External Examiner automatically becomes their instructor — assigned immediately if already selected, or as soon as it is selected afterward."
                      : "Each enrolled student's own accepted Major Advisor automatically becomes their instructor when they register."}
                    {" "}No instructor is pre-assigned to this offering itself.
                  </div>
                </div>
              ) : (
              <div>
                <label className="block text-base font-semibold text-gray-700 mb-1">
                  Assign Faculty ({selectedFaculty.length}/{MAX_OFFERING_FACULTY}) — select 1 to {MAX_OFFERING_FACULTY} and mark exactly one Leader *
                </label>
                {selectedFaculty.length > 0 && (
                  <div className="space-y-1.5 mb-2">
                    {selectedFaculty.map((f) => (
                      <div key={f.id} className="flex items-center justify-between p-2 bg-gray-50 rounded-lg text-sm">
                        <label className="flex items-center gap-2 cursor-pointer">
                          <input type="radio" name="leader" checked={leaderId === f.id} onChange={() => setLeaderId(f.id)} />
                          <span className="font-medium">{f.name}</span>{f.dept && <span className="text-xs text-gray-500">({f.dept})</span>}
                          {leaderId === f.id && <span className="flex items-center gap-1 text-xs font-semibold text-amber-700"><Crown size={11} /> Leader</span>}
                        </label>
                        <button type="button" onClick={() => removeFaculty(f.id)} className="text-gray-400 hover:text-red-600"><X size={14} /></button>
                      </div>
                    ))}
                  </div>
                )}
                <label className="flex items-start gap-2 text-sm text-gray-700 mb-2">
                  <input type="checkbox" className="mt-0.5" checked={otherDepts} onChange={(e) => { setOtherDepts(e.target.checked); setFacultySearch(""); }} />
                  <span>Include faculty from other departments <span className="block text-xs text-gray-500">Use this when the HODs have agreed. Their own HODs are informed by email.</span></span>
                </label>
                {selectedFaculty.length < MAX_OFFERING_FACULTY && (
                  <div className="relative">
                    <Search size={14} className="absolute left-3 top-1/2 -translate-y-1/2 text-gray-400" />
                    {/* Opens the full department faculty list on click/focus (not
                        only once the user starts typing) — BUSINESS_LOGIC.md
                        Section N: search narrows the list, it doesn't gate it. */}
                    <input value={facultySearch} onChange={(e) => setFacultySearch(e.target.value)}
                      onFocus={() => setFacultyOpen(true)}
                      onBlur={() => setTimeout(() => setFacultyOpen(false), 150)}
                      placeholder={otherDepts ? "Type at least 2 letters to search faculty of all departments…" : "Click to browse or search faculty…"}
                      className="w-full pl-8 pr-3 py-2 border border-gray-300 rounded-xl text-sm focus:outline-none focus:ring-2 focus:ring-[#0D6E6E]" />
                    {facultyOpen && (
                      <div className="mt-1 border border-gray-200 rounded-xl max-h-48 overflow-y-auto absolute z-10 bg-white w-full shadow-lg">
                        {filteredFaculty.length === 0 ? (
                          <p className="text-sm text-gray-500 p-2">{otherDepts ? (otherSearch.length < 2 ? "Type at least 2 letters of the name." : "No matching faculty.") : !offeringDepartmentId ? "Select a department first." : facultyUsers.length === 0 ? "No faculty found in this department." : "No matching faculty."}</p>
                        ) : filteredFaculty.slice(0, 20).map((f) => (
                          <button key={f.id} type="button" onMouseDown={(e) => e.preventDefault()} onClick={() => { addFaculty(f); setFacultyOpen(false); }}
                            className="w-full flex items-center justify-between text-left px-3 py-2 text-sm hover:bg-[#E6F4F4]">
                            <span>{f.full_name}{f.departments?.length ? ` — ${f.departments.join(", ")}` : f.designation ? ` — ${f.designation}` : ""}</span>
                            <UserPlus size={13} className="text-[#0D6E6E]" />
                          </button>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
              )}
            </div>
            <div className="flex gap-3 mt-5">
              <button onClick={closeOfferingModal}
                className="flex-1 py-2.5 border border-gray-200 rounded-xl text-base font-medium hover:bg-gray-50">Cancel</button>
              <button
                onClick={() => {
                  if (!offeringForm.calendar_id || !offeringForm.course_id || (!isUgOffering && !offeringForm.semester_id)) {
                    toast.error("Academic year, semester and course are required."); return;
                  }
                  if (isUgOffering && (!ugProgramId || !ugYear)) { toast.error("UG programme and professional year are required."); return; }
                  if (!isHod && !offeringForm.department_id) { toast.error("Department is required."); return; }
                  if (isResearchOffering) {
                    if (!offeringForm.research_assignment_type) { toast.error("Select a Research Course Assignment strategy."); return; }
                  } else {
                    if (selectedFaculty.length === 0) { toast.error("Select at least 1 faculty member."); return; }
                    if (!leaderId) { toast.error("Mark exactly one faculty member as Leader."); return; }
                  }
                  createOffering.mutate();
                }}
                disabled={createOffering.isPending}
                className="flex-1 py-2.5 bg-[#0D6E6E] text-white rounded-xl text-base font-bold hover:bg-[#178F8F] disabled:opacity-60">
                {createOffering.isPending ? "Creating…" : "Offer Course"}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Offering View Details modal */}
      {selectedOffering && (
        <div className="fixed inset-0 bg-black/40 z-[60] flex items-center justify-center p-4">
          <div className="bg-white rounded-2xl shadow-2xl w-full max-w-2xl max-h-[90vh] overflow-y-auto">
            <div className="flex items-start justify-between px-6 py-5 border-b border-gray-100">
              <div>
                <p className="font-mono text-sm text-[#0D6E6E] font-bold">{selectedOffering.course_number}</p>
                <h3 className="text-xl font-bold text-gray-900">{selectedOffering.course_title}</h3>
              </div>
              <button onClick={() => setSelectedOffering(null)} className="text-gray-400 hover:text-gray-700"><X size={20} /></button>
            </div>
            <div className="p-6 space-y-5">
              <div className="grid grid-cols-2 md:grid-cols-3 gap-4 bg-gray-50 rounded-xl p-4">
                <div><p className="text-xs font-semibold text-gray-500 uppercase">Department</p><p className="text-sm text-gray-800">{selectedOffering.department_name ?? "—"}</p></div>
                <div><p className="text-xs font-semibold text-gray-500 uppercase">Credit</p><p className="text-sm text-gray-800 font-mono">{selectedOffering.credit_structure}</p></div>
                <div><p className="text-xs font-semibold text-gray-500 uppercase">Semester</p><p className="text-sm text-gray-800">{selectedOffering.professional_year ? UG_YEAR_LABELS[selectedOffering.professional_year] : (selectedOffering.semester_name ?? "—")}</p></div>
                <div><p className="text-xs font-semibold text-gray-500 uppercase">Credit Type</p><p className="text-sm text-gray-800">{selectedOffering.credit_type ? CREDIT_TYPE_LABELS[selectedOffering.credit_type] : "—"}</p></div>
                <div><p className="text-xs font-semibold text-gray-500 uppercase">Section</p><p className="text-sm text-gray-800">{selectedOffering.section ?? "—"}</p></div>
                <div><p className="text-xs font-semibold text-gray-500 uppercase">Status</p><p className="text-sm text-gray-800 capitalize">{selectedOffering.status}</p></div>
                {selectedOffering.is_research && (
                  <div><p className="text-xs font-semibold text-gray-500 uppercase">Research Course Assignment</p><p className="text-sm text-gray-800">{researchAssignmentTypeLabel(selectedOffering.research_assignment_type)}</p></div>
                )}
              </div>
              <div>
                <h4 className="text-base font-bold text-gray-900 mb-2">Course Instructors</h4>
                <div className="bg-white border border-gray-200 rounded-xl overflow-hidden overflow-x-auto">
                  {selectedOffering.is_research ? (
                    <p className="text-sm text-gray-600 text-center py-6 px-4">
                      No instructor is pre-assigned to a Research Course offering. Each enrolled student's own{" "}
                      {selectedOffering.research_assignment_type === "external_examiner" ? "selected thesis External Examiner" : "accepted Major Advisor"}{" "}
                      automatically becomes their instructor.
                    </p>
                  ) : selectedOffering.faculty.length === 0 ? (
                    <p className="text-sm text-gray-600 text-center py-6">No instructors assigned yet.</p>
                  ) : (
                    <table className="w-full text-sm">
                      <thead className="bg-gray-50 border-b border-gray-200">
                        <tr>{["Sl No", "Name", "Designation", "Department", "Leader"].map((h) => (
                          <th key={h} className="text-left px-4 py-2.5 font-semibold text-gray-700">{h}</th>
                        ))}</tr>
                      </thead>
                      <tbody>
                        {selectedOffering.faculty.map((f, i) => (
                          <tr key={f.id} className={i % 2 === 0 ? "bg-white" : "bg-gray-50/50"}>
                            <td className="px-4 py-2.5 text-gray-600">{i + 1}</td>
                            <td className="px-4 py-2.5 font-medium text-gray-900">{f.name}</td>
                            <td className="px-4 py-2.5 text-gray-600">{f.designation ?? "—"}</td>
                            <td className="px-4 py-2.5 text-gray-600">{f.department_name ?? "—"}</td>
                            <td className="px-4 py-2.5">
                              {f.is_leader ? (
                                <span className="inline-flex items-center gap-1 px-2 py-0.5 bg-amber-100 text-amber-700 rounded-full text-xs font-semibold">
                                  <Crown size={11} /> Leader
                                </span>
                              ) : <span className="text-gray-400 text-xs">—</span>}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}
                </div>
              </div>
            </div>
          </div>
        </div>
      )}

      {confirm && <ConfirmDialog title={confirm.title} message={confirm.message} confirmLabel={confirm.confirmLabel} confirmClassName={confirm.confirmClassName} onConfirm={() => { confirm.action(); setConfirm(null); }} onCancel={() => setConfirm(null)} />}
    </div>
  );
}
