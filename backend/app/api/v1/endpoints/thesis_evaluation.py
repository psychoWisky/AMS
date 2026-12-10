"""External Examiner's thesis evaluation: the PG-29 report, marks (gradesheet), remuneration bill and optional marked-up thesis — filled by the assigned
examiner, or by the Incharge Academic Cell on their behalf when the examiner does not use AMS. Everything then goes to the Incharge, who records the final
marks (average of the examiners); DPGS approves, and the marks enter the student's result for the External-Examiner research course.
Routes live under /thesis and are registered before thesis.router (so /thesis/evaluation-form is not read as a thesis id)."""
import os
import secrets
import urllib.parse
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.v1.endpoints import thesis as T
from app.core.dependencies import get_current_user, require_roles
from app.core.grading_calc import compute_entry_outcome, format_gpa
from app.core.student_scope import INCHARGE_SCOPE_ROLES, _INCHARGE_SCOPE_BY_ROLE, incharge_can_access_program, resolve_student_program
from app.db.base import get_db
from app.models.audit import AuditLog, Notification
from app.models.course import CourseOffering
from app.models.enrollment import StudentEnrollment
from app.models.grading import GradeEntry, GradeSheet, GradesheetComponent
from app.models.thesis import Thesis, ThesisExternalEvaluation
from app.models.user import User, UserRole, UserRoleAssignment

router = APIRouter(prefix="/thesis", tags=["Thesis Evaluation"])

BILL_RATES = {"PG": 2000, "PhD": 3000}   # rupees per thesis evaluated (product owner, 2026-12-07)
ACCEPTANCE = {
    "accepted": "The thesis is accepted and considered fit enough for conducting the examination",
    "revise": "The thesis is accepted after the suggested revisions",
    "rejected": "The thesis is not accepted",
}
PUBLICATION = {
    "fit": "The thesis is fit for publication in its original form or in any modified form",
    "not_fit": "The thesis is not fit for publication",
}
# Form PG-29, "Report in Detail" — chapter-wise questions.
SECTIONS = [
    ("I", "Introduction", [
        "Has the author been able to introduce the theme of research with justification of conducting the research work?",
        "Are the objectives well defined, relevant to the theme of research, and achievable?"]),
    ("II", "Review of Literature", [
        "Is the review relevant to the theme of research?", "Is the review exhaustive and critical?",
        "Are all works cited in the chapter “Bibliography”?"]),
    ("III", "Materials and Methods/Methodology", [
        "Has the author adequately described the materials used and the methodologies adopted in carrying out the research, in a comprehensible manner?",
        "Does the information provided in this chapter adequately match the findings?"]),
    ("IV", "Experimental Findings/Results and Discussion", [
        "Are the findings/results presented systematically and clearly?",
        "Has the author adequately used tables, graphs, drawings, photographs etc. to explain the findings/ are some of them redundant?",
        "Has the author discussed the findings logically and critically, in relevance to earlier works of similar nature?",
        "Has the author been able to draw inferences and attain the set objectives?"]),
    ("V", "Discussion", [
        "Has the author discussed the findings logically as well as critically, in relevance to earlier works of similar nature, if any?",
        "Has the author been able to draw inferences from the research and attain the set objectives?",
        "Does the chapter look like a mere repetition of the previous chapter ‘Experimental Findings’?"]),
    ("VI", "Summary and Conclusion/Summary Report", [
        "Does the chapter reflect the nature of work, time, place, objectives, and brief methodology?",
        "Are the important features of the findings placed systematically and clearly?"]),
    ("VII", "References/Bibliography", [
        "Are all references cited in the text listed in this chapter?", "Are all references written and arranged following standard norms?"]),
    ("VIII", "Appendix(ces)", ["Are the Appendices supportive to the research work?"]),
    ("IX", "Abstract", ["Does the Abstract reflect the purpose of the research, methods used, important findings, and their significance?"]),
]
QUESTION_KEYS = [f"{num}.{i}" for num, _, qs in SECTIONS for i in range(1, len(qs) + 1)]
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_MARKS_COMPONENT = [{"code": "end_term", "component_type": "theory", "max_marks": 100}]


def _text(v: str) -> str:
    v = (v or "").strip()
    if not v:
        raise ValueError("Every question must be answered.")
    return v[:4000]


class AppointmentNoIn(BaseModel):
    appointment_no: str = Field(min_length=1, max_length=100)

    @field_validator("appointment_no")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Enter the appointment number.")
        return v


class EvaluationIn(BaseModel):
    acceptance: Literal["accepted", "revise", "rejected"]
    publication: Literal["fit", "not_fit"]
    answers: dict[str, str]
    correctness: str
    improvements: str
    comments: str = ""
    marks: Decimal = Field(ge=0, le=100, decimal_places=2)
    account_no: str = Field(pattern=r"^\d{6,20}$")
    bank_name: str = Field(min_length=2, max_length=120)
    branch: str = Field(min_length=2, max_length=120)
    ifsc: str = Field(pattern=r"^[A-Z]{4}0[A-Z0-9]{6}$")

    _required = field_validator("correctness", "improvements")(_text)

    @field_validator("answers")
    @classmethod
    def _all_answered(cls, v: dict) -> dict:
        if set(v) != set(QUESTION_KEYS):
            raise ValueError("Every question must be answered.")
        return {k: _text(x) for k, x in v.items()}


def outcome(marks: Decimal) -> dict:
    """The AMS grading rule for marks out of 100: pass/fail from the grade scale, grade point = marks / 10 (3 decimals)."""
    o = compute_entry_outcome(_MARKS_COMPONENT, {"end_term": marks})
    failed = o["grade_letter"] == "F"
    return {**o, "grade_text": "F" if failed else format_gpa(Decimal(str(o["grade_points"]))), "remark": "Fail" if failed else "Pass"}


async def _evaluation_for_actor(thesis_id: UUID, evaluation_id: UUID, user: User, db: AsyncSession, *, pending: bool = True):
    t = await T._get_thesis(thesis_id, db)
    ev = next((e for e in t.evaluations if e.id == evaluation_id), None)
    if not ev:
        raise HTTPException(404, "Evaluation not found.")
    if user.active_role == UserRole.EXTERNAL_EXAMINER:
        mine = await T._my_examiner_evaluation(t, user)
        if not mine or mine.id != ev.id:
            raise HTTPException(404, "Evaluation not found.")
    else:
        await T._authorize_view(t, user, db)
    if pending and not T._open_for_submission(ev, t):
        raise HTTPException(400, "This evaluation is not currently open for submission.")
    return t, ev


def _audit(db, request: Request, user: User, action: str, entity_id) -> None:
    db.add(AuditLog(user_id=user.id, action=action, entity_type="thesis_external_evaluation", entity_id=str(entity_id),
                    ip_address=request.client.host if request.client else None, user_agent=request.headers.get("user-agent"), role_context=user.active_role.value))


async def _notify_incharge(db: AsyncSession, t: Thesis) -> None:
    program = await resolve_student_program(t.student_id, db)
    rows = (await db.execute(select(UserRoleAssignment.user_id, UserRoleAssignment.role).join(User, User.id == UserRoleAssignment.user_id)
                             .where(UserRoleAssignment.role.in_(INCHARGE_SCOPE_ROLES), User.is_active == True))).all()  # noqa: E712
    for uid in {u for u, role in rows if incharge_can_access_program({_INCHARGE_SCOPE_BY_ROLE[role]}, program)}:
        db.add(Notification(user_id=uid, type="workflow", title="Thesis evaluation received", entity_type="thesis", entity_id=str(t.id),
                            message=f"All examiner evaluations for {t.student.full_name} are in. Please create the final gradesheet."))


@router.get("/evaluation-form")
async def evaluation_form(_: User = Depends(get_current_user)):
    return {
        "acceptance": ACCEPTANCE, "publication": PUBLICATION,
        "sections": [{"number": n, "title": title, "questions": [{"key": f"{n}.{i}", "text": q} for i, q in enumerate(qs, 1)]} for n, title, qs in SECTIONS],
    }


@router.post("/{thesis_id}/evaluations/{evaluation_id}/submit", status_code=201)
async def submit_evaluation(
    thesis_id: UUID, evaluation_id: UUID, body: EvaluationIn, request: Request,
    db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.EXTERNAL_EXAMINER, *INCHARGE_SCOPE_ROLES)),
):
    t, ev = await _evaluation_for_actor(thesis_id, evaluation_id, user, db)
    data = body.model_dump()
    ev.marks = data.pop("marks")
    ev.bill = {k: data.pop(k) for k in ("account_no", "bank_name", "branch", "ifsc")}
    ev.report_form = data
    ev.entered_by = None if user.active_role == UserRole.EXTERNAL_EXAMINER else user.id
    ev.status = "submitted"
    ev.submitted_at = datetime.now(timezone.utc)
    await db.flush()
    if all(e.status in ("submitted", "approved") for e in t.evaluations):
        t.status = "incharge_final_pending"
        await _notify_incharge(db, t)
    _audit(db, request, user, "thesis.evaluation_submitted" if ev.entered_by is None else "thesis.evaluation_submitted_by_incharge", ev.id)
    await db.commit()
    return {"message": "Evaluation submitted to the Incharge Academic Cell.", "status": ev.status}


@router.post("/{thesis_id}/evaluations/{evaluation_id}/evaluated-thesis", status_code=201)
async def upload_evaluated_thesis(
    thesis_id: UUID, evaluation_id: UUID, file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(UserRole.EXTERNAL_EXAMINER, *INCHARGE_SCOPE_ROLES)),
):
    t, ev = await _evaluation_for_actor(thesis_id, evaluation_id, user, db)
    data, _ = await T._validate_docx_upload(file)
    ev.thesis_stored_filename = f"{secrets.token_hex(16)}.docx"
    T._write_stored(t.id, ev.thesis_stored_filename, data)
    ev.thesis_original_filename = os.path.basename((file.filename or "evaluated_thesis.docx").replace("\\", "/"))[:255]
    await db.commit()
    return {"message": "Marked-up thesis uploaded."}


@router.get("/{thesis_id}/evaluations/{evaluation_id}/evaluated-thesis")
async def download_evaluated_thesis(
    thesis_id: UUID, evaluation_id: UUID, db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.EXTERNAL_EXAMINER, UserRole.DPGS, UserRole.SUPER_ADMIN, *INCHARGE_SCOPE_ROLES, *T._BELOW_INCHARGE)),
):
    t, ev = await _evaluation_for_actor(thesis_id, evaluation_id, user, db, pending=False)
    if user.active_role in T._BELOW_INCHARGE and not (ev.status == "approved" and await T._viva_sent(t.student_id, db)):
        raise HTTPException(404, "No marked-up thesis was uploaded.")
    if not ev.thesis_stored_filename:
        raise HTTPException(404, "No marked-up thesis was uploaded.")
    return Response(T._read_stored(t.id, ev.thesis_stored_filename), media_type=_DOCX,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{urllib.parse.quote(ev.thesis_original_filename or 'evaluated_thesis.docx', safe='')}"})


def _date(value: Optional[datetime]) -> str:
    return value.strftime("%d/%m/%Y") if value else "—"


async def _research_enrollment(t: Thesis, db: AsyncSession) -> Optional[StudentEnrollment]:
    """The student's registration in the research course the HOD offered with the "external_examiner" assignment — the Thesis Evaluation course."""
    rows = (await db.execute(
        select(StudentEnrollment).options(selectinload(StudentEnrollment.offering).selectinload(CourseOffering.course))
        .join(CourseOffering, CourseOffering.id == StudentEnrollment.offering_id)
        .where(StudentEnrollment.student_id == t.student_id, StudentEnrollment.status == "approved", CourseOffering.research_assignment_type == "external_examiner")
        .order_by(CourseOffering.created_at.desc())
    )).scalars().all()
    return rows[0] if rows else None


async def _context(t: Thesis, db: AsyncSession) -> dict:
    program = await resolve_student_program(t.student_id, db)
    enrollment = await _research_enrollment(t, db)
    course = enrollment.offering.course if enrollment else None
    return {
        "title": t.title_snapshot or "—", "student_name": t.student.full_name, "student_roll": t.student.student_roll or "—",
        "degree": t.student.program.name if t.student.program else "—", "department": t.student.department.name if t.student.department else "—",
        "faculty": getattr(program, "faculty", None) or "Veterinary", "level": program.level if program else "PG",
        "course": f"{course.course_number} — {course.title}" if course else None,
        "credits": f"{course.credit_theory}/{course.credit_practical}" if course else "—",
    }


async def _examiner(ev: ThesisExternalEvaluation, db: AsyncSession) -> dict:
    proposal = ev.assignment.selection_result.proposal
    return {
        "examiner_name": T._person_name(ev.assignment.examiner.user) or proposal.name_snapshot, "designation": proposal.designation_snapshot or "—",
        "address": proposal.institution_snapshot or "—", "contact": proposal.phone_snapshot or "—",
        "entered_by": bool(ev.entered_by), "date": _date(ev.submitted_at), "appointed": _date(ev.assignment.created_at),
    }


def _pdf(data: bytes, name: str) -> Response:
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{name}.pdf"'})


@router.patch("/{thesis_id}/evaluations/{evaluation_id}/appointment-no")
async def set_appointment_no(
    thesis_id: UUID, evaluation_id: UUID, body: AppointmentNoIn, request: Request,
    db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*INCHARGE_SCOPE_ROLES)),
):
    """The examiner's appointment number for the remuneration bill — typed in by the Incharge Academic Cell (their programme scope is checked by `_authorize_view`)."""
    _, ev = await _evaluation_for_actor(thesis_id, evaluation_id, user, db, pending=False)
    ev.appointment_no = body.appointment_no
    _audit(db, request, user, "thesis.evaluation_appointment_no_set", ev.id)
    await db.commit()
    return {"message": "Appointment number saved.", "appointment_no": ev.appointment_no}


@router.get("/{thesis_id}/evaluations/{evaluation_id}/documents/{kind}")
async def evaluation_document(
    thesis_id: UUID, evaluation_id: UUID, kind: Literal["report", "gradesheet", "bill"],
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
):
    """The three forms, rendered on demand. Gradesheet and bill: the examiner (own), Incharge, DPGS, Super Admin (VC: gradesheet).
    The report additionally reaches other viewers once DPGS has approved it — Student, Major Advisor and HOD only after "Send for Viva Voce"."""
    t, ev = await _evaluation_for_actor(thesis_id, evaluation_id, user, db, pending=False)
    role = user.active_role
    allowed = {UserRole.EXTERNAL_EXAMINER, UserRole.DPGS, UserRole.SUPER_ADMIN, *INCHARGE_SCOPE_ROLES}
    if kind == "gradesheet":
        allowed.add(UserRole.VICE_CHANCELLOR)
    if role not in allowed and not (kind == "report" and ev.status == "approved"
                                    and (role not in T._BELOW_INCHARGE or await T._viva_sent(t.student_id, db))):
        raise HTTPException(404, "Document not found.")
    if ev.report_form is None or (kind == "bill" and not T._can_see_bill(ev, user)):
        raise HTTPException(404, "Document not found.")
    d = {**await _context(t, db), **await _examiner(ev, db)}
    if kind == "report":
        form = ev.report_form
        d.update(acceptance=ACCEPTANCE[form["acceptance"]], publication=PUBLICATION[form["publication"]],
                 sections=[{"number": n, "title": title, "rows": [{"q": q, "a": form["answers"].get(f"{n}.{i}", "—")} for i, q in enumerate(qs, 1)]} for n, title, qs in SECTIONS],
                 correctness=form["correctness"], improvements=form["improvements"], comments=form.get("comments") or "—")
    elif kind == "gradesheet":
        o = outcome(ev.marks)
        d.update(marks=f"{ev.marks:.2f}", grade=o["grade_text"], remark=o["remark"], final=False)
    else:
        d.update(**ev.bill, appointment_no=ev.appointment_no or "—", rate=BILL_RATES.get(d["level"], BILL_RATES["PG"]), particulars="Ph.D Thesis Evaluation" if d["level"] == "PhD" else "Masters Thesis Evaluation")
    return _pdf(await T._render_or_503(f"thesis_evaluation_{kind}.html", d), f"Thesis_Evaluation_{kind}")


@router.post("/{thesis_id}/final-gradesheet", status_code=201)
async def create_final_gradesheet(
    thesis_id: UUID, request: Request, db: AsyncSession = Depends(get_db), user: User = Depends(require_roles(*INCHARGE_SCOPE_ROLES)),
):
    """The Incharge records the final marks — the average of the examiners' marks (computed here, never typed) — and sends the thesis to DPGS."""
    t = await T._get_thesis(thesis_id, db)
    await T._authorize_view(t, user, db)
    if t.status != "incharge_final_pending":
        raise HTTPException(400, "The final gradesheet can be created only once every examiner has submitted.")
    marks = [e.marks for e in t.evaluations]
    if None in marks:
        raise HTTPException(400, "An examiner has no marks yet (only a report file). Enter that evaluation first.")
    t.final_marks = (sum(marks, Decimal("0")) / len(marks)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    t.final_marks_by, t.final_marks_at = user.id, datetime.now(timezone.utc)
    t.status = "dpgs_final_pending"
    _audit(db, request, user, "thesis.final_gradesheet_created", t.id)
    await db.commit()
    return {"message": "Final gradesheet created and sent to DPGS.", "final_marks": float(t.final_marks)}


@router.get("/{thesis_id}/final-gradesheet")
async def final_gradesheet(thesis_id: UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    t = await T._get_thesis(thesis_id, db)
    await T._authorize_view(t, user, db)
    staff = user.active_role in (UserRole.DPGS, UserRole.SUPER_ADMIN, UserRole.VICE_CHANCELLOR, *INCHARGE_SCOPE_ROLES)
    if t.final_marks is None or not staff:
        raise HTTPException(404, "Document not found.")
    o = outcome(t.final_marks)
    by = await db.get(User, t.final_marks_by) if t.final_marks_by else None
    d = {**await _context(t, db), "marks": f"{t.final_marks:.2f}", "grade": o["grade_text"], "remark": o["remark"], "final": True,
         "incharge_name": by.full_name if by else "—", "date": _date(t.final_marks_at), "examiner_count": len(t.evaluations)}
    return _pdf(await T._render_or_503("thesis_evaluation_gradesheet.html", d), "Thesis_Final_Gradesheet")


async def post_result(t: Thesis, db: AsyncSession) -> None:
    """On DPGS final approval: put the final marks into the Thesis Evaluation course as an approved gradesheet entry, which result compilation reads.
    shortcut: a student not registered in such a course gets no entry (the final gradesheet PDF still exists); add a warning if that happens in practice."""
    enrollment = await _research_enrollment(t, db)
    if t.final_marks is None or enrollment is None:
        return
    o = outcome(t.final_marks)
    now = datetime.now(timezone.utc)
    sheet = GradeSheet(offering_id=enrollment.offering_id, status="approved", is_locked=True, created_by=t.final_marks_by,
                       submitted_at=t.final_marks_at, finalized_at=now, total_theory_marks=Decimal("100"))
    db.add(sheet)
    await db.flush()
    db.add(GradesheetComponent(sheet_id=sheet.id, code="end_term", name="Thesis Evaluation", component_type="theory", max_marks=Decimal("100")))
    db.add(GradeEntry(sheet_id=sheet.id, student_id=t.student_id, enrollment_id=enrollment.id, total_marks=float(o["grand_total"]),
                      theory_total=o["theory_total"], practical_total=o["practical_total"], marks_percent=o["marks_percent"],
                      grade_letter=o["grade_letter"], grade_points=o["grade_points"], updated_by=t.final_marks_by))
