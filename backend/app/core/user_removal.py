"""Removing a staff account: dependency alerts, deactivate, hard delete (BUSINESS_LOGIC.md AO).

* **Blocking dependencies** = work the person still owns. Both Deactivate and Delete are refused until it is
  reassigned: Advisory Committee membership, approval stages / signatures assigned to them and still pending,
  teaching an offering that is not closed (incl. per-student Research Course instructor), an active External
  Examiner assignment.
* **Records** = every other row in any table that references the account (found from the database's own foreign
  keys, so new tables are covered automatically). Any record => Delete is refused (history must keep its author);
  Deactivate is allowed. The account's own rows — sessions, role assignments, notifications — are not records:
  they are removed with it.
* Super Admin safety: never delete yourself; never deactivate/delete the last active Super Admin; both actions run
  under the shared Super Admin lock protocol (`app/core/super_admin_guard.py`).
"""
from typing import Optional
from uuid import UUID

from fastapi import HTTPException, Request
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.withdrawal import not_withdrawn
from app.core.dependencies import staff_user_clause
from app.core.super_admin_guard import count_other_active_super_admins, is_active_super_admin, lock_actor_and_target
from app.models.audit import AuditLog, Notification
from app.models.comprehensive_exam import ComprehensiveExamExternalReportSignature, ComprehensiveExamVivaReportSignature
from app.models.course import CourseOffering, OfferingFaculty
from app.models.enrollment import StudentEnrollment
from app.models.external_examiner import ExternalExaminer, ExternalExaminerApprovalStage, ExternalExaminerAssignment
from app.models.faculty_deletion import FacultyDeletionRequest
from app.models.grading import GradesheetStage
from app.models.progress_report import ProgressReportApprovalStage
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.synopsis import SynopsisApprovalStage
from app.models.thesis import FinalCertificateSignature, ThesisApprovalStage, ThesisSeminarCertificateSignature
from app.models.user import Department, RefreshToken, User, UserRoleAssignment

# The account's own rows, removed together with it (never "records").
_OWNED = {
    ("ams_refresh_tokens", "user_id"), ("ams_user_role_assignments", "user_id"),
    ("ams_notifications", "user_id"), ("ams_faculty_deletion_requests", "faculty_id"),
}
_LABELS = {
    "ams_audit_logs": "Audit log entries", "ams_committee_members": "Advisory Committee memberships",
    "ams_offering_faculty": "Course teaching assignments", "ams_student_enrollments": "Course enrollments",
    "ams_courses": "Courses", "ams_course_offerings": "Course offerings", "ams_grade_sheets": "Gradesheets",
    "ams_grade_entries": "Grade entries", "ams_gradesheet_stages": "Gradesheet approvals",
    "ams_gradesheet_cycles": "Gradesheet submissions", "ams_approval_stages": "Grading approvals",
    "ams_synopsis_approval_stages": "Synopsis approvals", "ams_thesis_approval_stages": "Thesis approvals",
    "ams_progress_report_approval_stages": "Progress Report approvals", "ams_ppw_approval_stages": "PPW approvals",
    "ams_external_examiner_approval_stages": "External Examiner approvals", "ams_thesis_documents": "Thesis documents",
    "ams_user_role_assignments": "Role assignments made for others", "ams_academic_calendars": "Academic calendars",
    "ams_faculty_deletion_requests": "Faculty deletion requests",
}

_FK_SQL = text("""
    SELECT c.conrelid::regclass::text AS tbl, a.attname AS col
    FROM pg_constraint c
    JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
    WHERE c.contype = 'f' AND c.confrelid = 'ams_users'::regclass AND array_length(c.conkey, 1) = 1
    ORDER BY 1, 2
""")


def _label(tbl: str, col: str) -> str:
    base = _LABELS.get(tbl) or tbl.removeprefix("ams_").replace("_", " ").capitalize()
    return f"{base} ({col.removesuffix('_id').replace('_', ' ')})"


async def record_counts(db: AsyncSession, user_id: UUID) -> list[dict]:
    """Every non-owned row referencing the user, grouped by table/column (counts > 0 only)."""
    refs = [(t, c) for t, c in (await db.execute(_FK_SQL)).all() if (t, c) not in _OWNED]
    if not refs:
        return []
    # Identifiers come from the database catalogue (quoted), never from input; the id is a bound parameter.
    union = " UNION ALL ".join(
        f"SELECT '{t}' AS tbl, '{c}' AS col, count(*) AS n FROM \"{t}\" WHERE \"{c}\" = :uid" for t, c in refs
    )
    rows = (await db.execute(text(union), {"uid": user_id})).all()
    return [{"label": _label(t, c), "table": t, "column": c, "count": n} for t, c, n in rows if n]


async def blocking_dependencies(db: AsyncSession, user_id: UUID) -> list[dict]:
    """Work the person still owns. Each item: {label, count, details[]} (details are student/course names)."""
    out: list[dict] = []

    async def add(label: str, q, details_q=None) -> None:
        n = (await db.execute(q)).scalar_one()
        if n:
            details = [d for d in (await db.execute(details_q.limit(10))).scalars().all() if d] if details_q is not None else []
            out.append({"label": label, "count": n, "details": details})

    student = User.__table__.alias("student")
    await add(
        "Advisory Committee member / Major Advisor",
        select(func.count()).select_from(CommitteeMember).join(AdvisoryCommittee, AdvisoryCommittee.id == CommitteeMember.committee_id)
        .where(CommitteeMember.faculty_id == user_id, not_withdrawn(AdvisoryCommittee.student_id)),
        select(func.concat(student.c.first_name, " ", student.c.last_name))
        .select_from(CommitteeMember).join(AdvisoryCommittee, AdvisoryCommittee.id == CommitteeMember.committee_id)
        .join(student, student.c.id == AdvisoryCommittee.student_id).where(CommitteeMember.faculty_id == user_id, student.c.withdrawn_at.is_(None)),
    )
    for model, label in ((SynopsisApprovalStage, "Pending Synopsis approvals"), (ThesisApprovalStage, "Pending Thesis approvals"),
                         (ProgressReportApprovalStage, "Pending Progress Report approvals"),
                         (ExternalExaminerApprovalStage, "Pending External Examiner approvals")):
        await add(label, select(func.count()).select_from(model).where(model.assignee_id == user_id, model.status == "pending"))
    await add("Pending Gradesheet approvals", select(func.count()).select_from(GradesheetStage)
              .where(GradesheetStage.assigned_user_id == user_id, GradesheetStage.status == "pending"))
    for model, label in ((ThesisSeminarCertificateSignature, "Pending PG25 signatures"),
                         (FinalCertificateSignature, "Pending PG-25(A) / Viva signatures"),
                         (ComprehensiveExamVivaReportSignature, "Pending Comprehensive Exam viva report signatures"),
                         (ComprehensiveExamExternalReportSignature, "Pending Comprehensive Exam external report signatures")):
        await add(label, select(func.count()).select_from(model).where(model.faculty_id == user_id, model.status == "pending"))
    await add("Teaching a course offering that is not closed",
              select(func.count()).select_from(OfferingFaculty).join(CourseOffering, CourseOffering.id == OfferingFaculty.offering_id)
              .where(OfferingFaculty.faculty_id == user_id, CourseOffering.status != "closed"))
    await add("Research Course instructor for students in an open offering",
              select(func.count()).select_from(StudentEnrollment).join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
              .where(StudentEnrollment.instructor_id == user_id, CourseOffering.status != "closed"))
    await add("Active External Examiner assignments",
              select(func.count()).select_from(ExternalExaminerAssignment).join(ExternalExaminer, ExternalExaminer.id == ExternalExaminerAssignment.examiner_id)
              .where(ExternalExaminer.user_id == user_id, ExternalExaminerAssignment.status == "active"))
    return out


async def removal_impact(db: AsyncSession, target: User, actor: Optional[User] = None) -> dict:
    """The dependency alert shown before Deactivate/Delete."""
    blocking = await blocking_dependencies(db, target.id)
    records = await record_counts(db, target.id)
    roles = (await db.execute(
        select(UserRoleAssignment.role, Department.name).outerjoin(Department, Department.id == UserRoleAssignment.department_id)
        .where(UserRoleAssignment.user_id == target.id)
    )).all()
    last_super_admin = await is_active_super_admin(db, target.id) and await count_other_active_super_admins(db, target.id) < 1
    is_self = actor is not None and actor.id == target.id
    reasons_delete = []
    if blocking:
        reasons_delete.append("Reassign the work listed under blocking dependencies first.")
    if records:
        reasons_delete.append("The account has records in AMS; it can only be deactivated so that history keeps its author.")
    if last_super_admin:
        reasons_delete.append("At least one active Super Admin must remain.")
    if is_self:
        reasons_delete.append("You cannot delete your own account.")
    return {
        "user_id": str(target.id), "name": target.full_name, "email": target.email, "is_active": target.is_active,
        "roles": [{"role": r.value, "department_name": d} for r, d in roles],
        "blocking": blocking, "records": records,
        "total_records": sum(r["count"] for r in records),
        "can_deactivate": target.is_active and not blocking and not last_super_admin,
        "can_delete": not reasons_delete,
        "delete_blocked_reasons": reasons_delete,
    }


async def assert_can_deactivate(db: AsyncSession, target_id: UUID) -> None:
    blocking = await blocking_dependencies(db, target_id)
    if blocking:
        raise HTTPException(409, "Cannot deactivate: reassign this person's current work first — " + "; ".join(f"{b['label']} ({b['count']})" for b in blocking) + ".")


async def _load_staff_target(db: AsyncSession, target_id: UUID) -> User:
    target = (await db.execute(select(User).where(User.id == target_id).execution_options(populate_existing=True))).scalar_one_or_none()
    if not target:
        raise HTTPException(404, "User not found.")
    if (await db.execute(select(User.id).where(User.id == target_id, staff_user_clause()))).scalar_one_or_none() is None:
        raise HTTPException(400, "Student accounts are managed under Students.")
    return target


async def deactivate_user(db: AsyncSession, target_id: UUID, actor: User) -> User:
    """Deactivate under the Super Admin lock protocol. Does not commit."""
    await lock_actor_and_target(db, actor.id, target_id)
    target = await _load_staff_target(db, target_id)
    if not target.is_active:
        raise HTTPException(400, "This account is already inactive.")
    await assert_can_deactivate(db, target_id)
    if await is_active_super_admin(db, target_id) and await count_other_active_super_admins(db, target_id) < 1:
        raise HTTPException(400, "Cannot change role/status: at least one active Super Admin must remain.")
    target.is_active = False
    return target


async def hard_delete_user(db: AsyncSession, target_id: UUID, actor: User, request: Optional[Request] = None, reason: Optional[str] = None) -> dict:
    """Permanently delete an account that has NO blocking dependencies and NO records. Audited. Does not commit."""
    if target_id == actor.id:
        raise HTTPException(400, "You cannot delete your own account.")
    await lock_actor_and_target(db, actor.id, target_id)
    target = await _load_staff_target(db, target_id)
    impact = await removal_impact(db, target, actor)
    if not impact["can_delete"]:
        raise HTTPException(409, "Cannot delete: " + " ".join(impact["delete_blocked_reasons"]))
    snapshot = {"name": target.full_name, "email": target.email, "employee_id": target.employee_id, "roles": impact["roles"]}
    await db.execute(update(FacultyDeletionRequest).where(FacultyDeletionRequest.faculty_id == target_id).values(faculty_id=None))
    for model in (RefreshToken, Notification, UserRoleAssignment):
        await db.execute(delete(model).where(model.user_id == target_id))
    db.expunge(target)
    try:
        await db.execute(delete(User).where(User.id == target_id))
        await db.flush()
    except IntegrityError:   # a record appeared concurrently — never half-delete
        raise HTTPException(409, "Cannot delete: the account gained records while this request was processed. Deactivate it instead.")
    db.add(AuditLog(
        user_id=actor.id, action="user.delete", entity_type="user", entity_id=str(target_id), old_value=snapshot,
        metadata_={"reason": reason} if reason else None, role_context=actor.active_role.value,
        ip_address=request.client.host if request and request.client else None,
        user_agent=request.headers.get("user-agent") if request else None,
    ))
    return snapshot


async def blocking_in_department(db: AsyncSession, user_id: UUID, department_id: UUID) -> list[dict]:
    """Current work tied to ONE department — checked before removing someone's FACULTY role in that department
    (BUSINESS_LOGIC.md AP): Advisory Committee seats for that department's students (approval stages and signatures
    follow from those seats), and teaching / Research Course instruction in that department's open offerings."""
    out: list[dict] = []
    student = User.__table__.alias("student")
    committee = (await db.execute(
        select(func.concat(student.c.first_name, " ", student.c.last_name)).select_from(CommitteeMember)
        .join(AdvisoryCommittee, AdvisoryCommittee.id == CommitteeMember.committee_id)
        .join(student, student.c.id == AdvisoryCommittee.student_id)
        .where(CommitteeMember.faculty_id == user_id, student.c.department_id == department_id, student.c.withdrawn_at.is_(None))
    )).scalars().all()
    if committee:
        out.append({"label": "Advisory Committee member / Major Advisor in this department", "count": len(committee), "details": committee[:10]})
    teaching = (await db.execute(
        select(func.count()).select_from(OfferingFaculty).join(CourseOffering, CourseOffering.id == OfferingFaculty.offering_id)
        .where(OfferingFaculty.faculty_id == user_id, CourseOffering.department_id == department_id, CourseOffering.status != "closed")
    )).scalar_one()
    if teaching:
        out.append({"label": "Teaching this department's course offerings that are not closed", "count": teaching, "details": []})
    instructing = (await db.execute(
        select(func.count()).select_from(StudentEnrollment).join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
        .where(StudentEnrollment.instructor_id == user_id, CourseOffering.department_id == department_id, CourseOffering.status != "closed")
    )).scalar_one()
    if instructing:
        out.append({"label": "Research Course instructor in this department's open offerings", "count": instructing, "details": []})
    return out
