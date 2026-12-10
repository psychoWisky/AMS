"""Standalone HTTP-level tests for Initial Thesis Management (BUSINESS_LOGIC.md
section AD).

Modelled directly on `tests/test_synopsis.py` / `tests/test_external_examiner.py`:
real FastAPI app via `httpx.ASGITransport`, real JWT sessions via
`create_access_token`/`RefreshToken` rows, a `record(name, ok, detail)` pass/fail
tracker, a `_run(name, fn)` wrapper so one failing test doesn't stop the run, and a
`_setup()`/`_teardown()` pair using a unique `_TAG = uuid.uuid4().hex[:6]` and
`zztest_thesis_...` prefix on every created row so cleanup is unambiguous. Real
students, committees, and single-holder role holders (INCHARGE_ACADEMIC_CELL,
DPGS, VICE_CHANCELLOR) are never touched; if a real holder of any of those already
exists, the run refuses to start. LIBRARIAN is NOT single-holder so no such check
is needed for it, but we do check no stray zztest_thesis_ users already exist.

Run with:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_thesis
"""
import asyncio
import hashlib
import io
import shutil
import sys
import uuid
from datetime import date, datetime, timezone

from app.models.academic import AcademicCalendar, Semester
from app.models.course import Course, CourseOffering
from app.models.enrollment import StudentEnrollment
from app.models.grading import GradeEntry, GradeSheet
import zipfile
from pathlib import Path

import httpx
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import selectinload

from app.api.v1.endpoints import thesis as thesis_module
from app.core.config import settings
from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.audit import AuditLog
from app.models.enrollment import CourseRegistration
from app.models.external_examiner import (
    ExternalExaminer, ExternalExaminerApprovalCycle, ExternalExaminerAssignment,
    ExternalExaminerProposal, ExternalExaminerSelection, ExternalExaminerSelectionResult,
)
from app.models.ppw import Ppw
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.thesis import (
    FinalCertificate, FinalCertificateSignature,
    Thesis, ThesisApprovalCycle, ThesisApprovalStage, ThesisDocument,
    ThesisExternalEvaluation, ThesisSeminarCertificate, ThesisSeminarCertificateSignature, ThesisSignature,
)
from app.models.user import College, Department, Program, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_thesis_"
_LABEL = "ZZTEST_THESIS"
_DEVICE = "ZZTEST-thesis"
_UPLOAD_ROOT = Path(settings.UPLOAD_DIR) / "thesis"

PASSED: list[str] = []
FAILED: list[tuple[str, str]] = []
U: dict[str, uuid.UUID] = {}           # user key -> id
TOK: dict[str, str] = {}               # token key -> access token
S: dict = {}                           # scratch
TH: dict[str, str] = {}                # student key -> Initial thesis id
FINAL_TH: dict[str, str] = {}          # student key -> Final thesis id
COMMITTEE: dict[str, uuid.UUID] = {}   # student key -> AdvisoryCommittee id
MEMBER: dict[str, uuid.UUID] = {}      # "student:facultykey" -> CommitteeMember id
EX: dict[str, uuid.UUID] = {}          # examiner key -> ExternalExaminer id
ASSIGN: dict[str, uuid.UUID] = {}      # "examinerkey:studentkey" -> ExternalExaminerAssignment id
THESIS_IDS: list[uuid.UUID] = []       # every thesis id created, for upload-dir cleanup


def record(name: str, ok: bool, detail: str = "") -> None:
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


# ── plumbing ─────────────────────────────────────────────────────────────────

async def _call(method: str, url: str, token, **kw) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers=headers, **kw)


async def _session(user_id, assignment_id=None) -> str:
    async with AsyncSessionLocal() as db:
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=user_id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(),
                             device_info=_DEVICE, active_role_assignment_id=assignment_id))
        await db.commit()
    return create_access_token(str(user_id), {"sid": str(rt)})


def _docx(body: str = "ZZTEST BODY") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<?xml version='1.0' encoding='UTF-8'?><Types/>")
        zf.writestr("word/document.xml",
                     f"<?xml version='1.0' encoding='UTF-8'?><w:document><w:body><w:p><w:r><w:t>{body}</w:t>"
                     "</w:r></w:p></w:body></w:document>")
    return buf.getvalue()


async def _mk_user(key, role, dept, *, program=None, college=None, roll=None, title=None, designation=None, active=True):
    async with AsyncSessionLocal() as db:
        u = User(email=f"{_PFX}{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"TH{key.upper()}", title=title,
                  designation=designation, role=role, department_id=dept.id if dept else None,
                  program_id=program.id if program else None, college_id=college.id if college else None,
                  student_roll=roll, mobile="9876543210", gender="Male", is_active=active, is_verified=True)
        db.add(u)
        await db.flush()
        U[key] = u.id
        if role != UserRole.STUDENT:
            db.add(UserRoleAssignment(user_id=u.id, role=role, department_id=dept.id if dept else None))
        await db.commit()


async def _mk_committee(student_key: str, ma_key: str, extra=(), ma_accepted=True, ma_active=True) -> None:
    async with AsyncSessionLocal() as db:
        c = AdvisoryCommittee(student_id=U[student_key], research_title="ZZTEST thesis committee", status="members_pending")
        db.add(c)
        await db.flush()
        COMMITTEE[student_key] = c.id
        m = CommitteeMember(committee_id=c.id, faculty_id=U[ma_key], role="major_advisor", accepted=ma_accepted)
        db.add(m)
        await db.flush()
        MEMBER[f"{student_key}:{ma_key}"] = m.id
        for fac_key, role in extra:
            em = CommitteeMember(committee_id=c.id, faculty_id=U[fac_key], role=role, accepted=True)
            db.add(em)
            await db.flush()
            MEMBER[f"{student_key}:{fac_key}"] = em.id
        await db.commit()
    if not ma_active:
        async with AsyncSessionLocal() as db:
            u = await db.get(User, U[ma_key])
            u.is_active = False
            await db.commit()


async def _mk_ppw(student_key: str, research_title) -> None:
    async with AsyncSessionLocal() as db:
        db.add(Ppw(student_id=U[student_key], status="draft", research_title=research_title))
        await db.commit()


async def _mk_examiner(key: str) -> None:
    """A reusable examiner identity + its AMS EXTERNAL_EXAMINER account, created
    directly (bypassing the VC-selection HTTP flow — same shortcut the task brief
    explicitly allows)."""
    async with AsyncSessionLocal() as db:
        u = User(email=f"{_PFX}ex_{key}_{_TAG}@example.com", first_name="ZZTEST", last_name=f"EX{key.upper()}",
                  role=UserRole.EXTERNAL_EXAMINER, is_active=True, is_verified=True)
        db.add(u)
        await db.flush()
        U[f"ex_{key}"] = u.id
        ex = ExternalExaminer(email=f"{_PFX}ex_{key}_{_TAG}@example.com", user_id=u.id)
        db.add(ex)
        await db.flush()
        EX[key] = ex.id
        await db.commit()


_SEL_CACHE: dict[str, tuple] = {}     # student_key -> (selection_id, cycle_id) — one selection per student
_SLOT_COUNTER: dict[str, int] = {}    # student_key -> next proposal slot_number


async def _mk_assignment(examiner_key: str, student_key: str, active: bool = True) -> uuid.UUID:
    """Directly builds the External Examiner Selection chain (selection -> cycle
    -> proposal -> result -> assignment) needed to give `student_key` an ACTIVE
    assignment to the reusable `examiner_key` identity, without running the full
    HTTP flow of that other module. `ExternalExaminerSelection.student_id` is
    UNIQUE, so a student who needs MULTIPLE examiners (PhD) reuses the same
    selection/cycle across calls, one new proposal slot per examiner."""
    async with AsyncSessionLocal() as db:
        if student_key in _SEL_CACHE:
            sel_id, cyc_id = _SEL_CACHE[student_key]
        else:
            sel = ExternalExaminerSelection(student_id=U[student_key], degree_level="PG", status="approved")
            db.add(sel)
            await db.flush()
            cyc = ExternalExaminerApprovalCycle(selection_id=sel.id, cycle_number=1, status="approved")
            db.add(cyc)
            await db.flush()
            sel_id, cyc_id = sel.id, cyc.id
            _SEL_CACHE[student_key] = (sel_id, cyc_id)
        slot = _SLOT_COUNTER.get(student_key, 0) + 1
        _SLOT_COUNTER[student_key] = slot
        prop = ExternalExaminerProposal(
            cycle_id=cyc_id, slot_number=slot, examiner_id=EX[examiner_key],
            name_snapshot=f"ZZTEST Examiner {examiner_key}", specialization_snapshot="ZZTEST Spec",
            designation_snapshot="Professor", email_snapshot=f"{_PFX}ex_{examiner_key}_{_TAG}@example.com",
            phone_snapshot="9876500000", institution_snapshot="ZZTEST Institution",
        )
        db.add(prop)
        await db.flush()
        res = ExternalExaminerSelectionResult(cycle_id=cyc_id, proposal_id=prop.id)
        db.add(res)
        await db.flush()
        asg = ExternalExaminerAssignment(examiner_id=EX[examiner_key], student_id=U[student_key],
                                          selection_result_id=res.id, status="active" if active else "completed")
        db.add(asg)
        await db.commit()
        ASSIGN[f"{examiner_key}:{student_key}"] = asg.id
        return asg.id


# ── DB read helpers ──────────────────────────────────────────────────────────

async def _row(sid) -> Thesis:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(Thesis).where(Thesis.id == uuid.UUID(sid)))).scalar_one()


async def _cycles(sid) -> list[ThesisApprovalCycle]:
    async with AsyncSessionLocal() as db:
        return list((await db.execute(
            select(ThesisApprovalCycle).where(ThesisApprovalCycle.thesis_id == uuid.UUID(sid)).order_by(ThesisApprovalCycle.cycle_number)
        )).scalars().all())


async def _stages(cycle_id) -> list[ThesisApprovalStage]:
    async with AsyncSessionLocal() as db:
        return list((await db.execute(
            select(ThesisApprovalStage).where(ThesisApprovalStage.cycle_id == cycle_id).order_by(ThesisApprovalStage.sequence)
        )).scalars().all())


async def _evaluations(sid) -> list[ThesisExternalEvaluation]:
    async with AsyncSessionLocal() as db:
        return list((await db.execute(
            select(ThesisExternalEvaluation).where(ThesisExternalEvaluation.thesis_id == uuid.UUID(sid))
        )).scalars().all())


# ── HTTP action helpers ──────────────────────────────────────────────────────

async def _create_thesis(student_key: str, expect=201) -> httpx.Response:
    r = await _call("POST", "/thesis", TOK[student_key], json={})
    assert r.status_code == expect, (r.status_code, r.text)
    if expect == 201:
        TH[student_key] = r.json()["id"]
        THESIS_IDS.append(uuid.UUID(TH[student_key]))
    return r


async def _detail(sid, token) -> dict:
    r = await _call("GET", f"/thesis/{sid}", token)
    assert r.status_code == 200, (r.status_code, r.text)
    return r.json()


async def _upload_doc(sid, doc_type, token, data=None, filename="doc.docx", ct=None) -> httpx.Response:
    data = data if data is not None else _docx()
    ct = ct if ct is not None else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    return await _call("POST", f"/thesis/{sid}/documents/{doc_type}", token, files={"file": (filename, data, ct)})


async def _upload_pdf(sid, doc_type, token, data=None) -> httpx.Response:
    return await _upload_doc(sid, doc_type, token, data=data or _pdf(), filename="doc.pdf", ct="application/pdf")


async def _make_submittable(student_key: str, percent: float = 5.0, software: str = "ZZTEST Turnitin", sid=None, final=False) -> None:
    """Initial: thesis .docx, no abstract. Final: thesis PDF + abstract. Student plagiarism report is PDF for both (0066)."""
    sid = sid or TH[student_key]
    tok = TOK[student_key]
    r = await (_upload_pdf(sid, "thesis_file", tok) if final else _upload_doc(sid, "thesis_file", tok))
    assert r.status_code == 201, r.text
    assert (await _call("PATCH", f"/thesis/{sid}", tok, json={"plagiarism_student_percent": percent, "plagiarism_software_name": software})).status_code == 200
    assert (await _upload_pdf(sid, "plagiarism_student_report", tok)).status_code == 201
    if final:
        assert (await _call("PATCH", f"/thesis/{sid}", tok, json={"abstract": "ZZTEST abstract text."})).status_code == 200


async def _submit(student_key: str, expect=200) -> httpx.Response:
    r = await _call("POST", f"/thesis/{TH[student_key]}/submit", TOK[student_key])
    assert r.status_code == expect, (r.status_code, r.text)
    return r


# PG25 / Certificate I plumbing (CORRECTED this revision — PG25 is Major-Advisor-driven, not
# HOD-driven; see BUSINESS_LOGIC.md AD.15). `_PG25_COMMITTEE_SIGNERS` lists the REQUIRED
# non-Major-Advisor committee signers per student key (derived from `_mk_committee(...)` in
# `_setup()` below) — every other student's committee has ONLY the Major Advisor, so after
# MA Submit there is nothing left for the Advisory Committee to do and PG25 goes straight to
# `hod_pending`. `_MA_KEY`/`_PG25_HOD` cover the students whose Major Advisor/department HOD
# are NOT "ma1"/"hod1".
_PG25_COMMITTEE_SIGNERS = {"s_lock": ["mem_lock"], "s_final2": ["mem_lock"]}
_PG25_HOD = {"s_deptb": "hod2"}
_MA_KEY = {"s_deptb": "ma_d2", "s_lock": "ma_lock", "s_final2": "ma_lock"}


def _ma_key_for(student_key: str) -> str:
    return _MA_KEY.get(student_key, "ma1")


def _eval_body(marks="92", **over) -> dict:
    from app.api.v1.endpoints.thesis_evaluation import QUESTION_KEYS
    return {"acceptance": "accepted", "publication": "fit", "answers": {k: f"Yes {k}" for k in QUESTION_KEYS}, "correctness": "It is OK",
            "improvements": "Marked in the thesis", "marks": marks, "account_no": "30252302863", "bank_name": "State Bank of India",
            "branch": "Guwahati Airport", "ifsc": "SBIN0003776", **over}


async def _evaluate(sid, evaluation_id, token, **over):
    return await _call("POST", f"/thesis/{sid}/evaluations/{evaluation_id}/submit", token, json=_eval_body(**over))


async def _final(sid):
    r = await _call("POST", f"/thesis/{sid}/final-gradesheet", TOK["incharge"])
    assert r.status_code == 201, r.text
    return r.json()["final_marks"]


async def _pdf_of(url, token) -> str:
    from io import BytesIO
    from pypdf import PdfReader
    r = await _call("GET", url, token)
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf", (url, r.status_code, r.text[:200])
    return " ".join(" ".join(p.extract_text() or "" for p in PdfReader(BytesIO(r.content)).pages).split())


async def _mk_thesis_evaluation_course(student_key: str) -> uuid.UUID:
    """The research course an HOD offers with the "external_examiner" assignment, with the student's approved registration in it."""
    async with AsyncSessionLocal() as db:
        cal = AcademicCalendar(name=f"{_PFX}cal_{_TAG}", academic_year="2090-91", start_date=date(2090, 7, 1), end_date=date(2091, 6, 30))
        db.add(cal)
        await db.flush()
        sem = Semester(calendar_id=cal.id, name="Semester I", start_date=date(2090, 7, 1), end_date=date(2090, 12, 31))
        course = Course(course_number=f"ZZTE-{_TAG}", title="Thesis Evaluation", credit_theory=3, credit_practical=5, category="research", program_level="PhD")
        db.add_all([sem, course])
        await db.flush()
        offering = CourseOffering(calendar_id=cal.id, semester_id=sem.id, course_id=course.id, research_assignment_type="external_examiner", status="published")
        db.add(offering)
        await db.flush()
        db.add(StudentEnrollment(student_id=U[student_key], offering_id=offering.id, status="approved"))
        await db.commit()
        S["te_course"] = (cal.id, course.id, offering.id)
        return offering.id


async def _complete_pg25(student_key: str) -> str:
    """Drives PG25 to fully "approved" for `student_key`'s Thesis: Major Advisor Satisfactory ->
    Submit (MA signs) -> every required (non-MA) Advisory Committee member signs -> the
    student's own-department HOD gives final approval. Idempotent: if PG25 is already approved
    (e.g. a more detailed dedicated test already drove it through), returns the existing
    certificate id without re-acting, so this helper is always safe to call unconditionally."""
    sid = TH[student_key]
    existing = await _detail(sid, TOK[student_key])
    if existing.get("pg25") and existing["pg25"]["status"] == "approved":
        return existing["pg25"]["id"]
    ma_key = _ma_key_for(student_key)
    hod_key = _PG25_HOD.get(student_key, "hod1")
    r = await _call("POST", f"/thesis/{sid}/pg25/satisfactory", TOK[ma_key])
    assert r.status_code == 201, r.text
    cert_id = r.json()["certificate_id"]
    r2 = await _call("POST", f"/thesis/{sid}/pg25/submit", TOK[ma_key])
    assert r2.status_code == 200, r2.text
    for fac_key in _PG25_COMMITTEE_SIGNERS.get(student_key, []):
        r3 = await _call("POST", f"/thesis/pg25/{cert_id}/sign", TOK[fac_key])
        assert r3.status_code == 200, r3.text
    r4 = await _call("POST", f"/thesis/pg25/{cert_id}/hod-approve", TOK[hod_key])
    assert r4.status_code == 200, r4.text
    return cert_id


async def _generate_cert_i(student_key: str, ma_key: str | None = None) -> httpx.Response:
    sid = TH[student_key]
    r = await _call("POST", f"/thesis/{sid}/certificate-i/generate", TOK[ma_key or _ma_key_for(student_key)])
    assert r.status_code == 201, r.text
    return r


async def _approve_ma(student_key: str) -> None:
    """Generates Certificate I (now mandatory, Section 20) then approves the Major Advisor
    stage — the drop-in replacement for a bare `_approve(sid, TOK[ma_key])` everywhere the
    Major Advisor stage is approved in this file."""
    ma_key = _ma_key_for(student_key)
    await _generate_cert_i(student_key, ma_key)
    await _approve(TH[student_key], TOK[ma_key])


_FINAL_HOD = {"s_final": "hod1", "s_final2": "hod1"}
_FINAL_LIBRARIAN = {"s_final": "librarian1", "s_final2": "librarian1"}
_FINAL_EXAMINER = {"s_final": "final", "s_final2": "final"}


async def _complete_initial_thesis(student_key: str) -> None:
    """Drives `student_key`'s Initial Thesis all the way to `approved` (Section 2 of the
    confirmed Final Thesis rules: Final Thesis creation is only reachable once Initial Thesis
    reaches its required approved state) — reusing every existing helper exactly as the
    Initial Thesis suite already does, end to end: PG25 -> submit -> MA (+Certificate I) -> HOD
    -> Librarian -> Incharge -> DPGS (send for evaluation) -> examiner report -> DPGS final."""
    ma_key = _ma_key_for(student_key)
    hod_key = _FINAL_HOD.get(student_key, "hod1")
    librarian_key = _FINAL_LIBRARIAN.get(student_key, "librarian1")
    examiner_key = _FINAL_EXAMINER.get(student_key, "shared")
    if student_key not in TH:
        await _create_thesis(student_key)
    status = (await _row(TH[student_key])).status
    if status == "approved":
        return
    if f"{examiner_key}:{student_key}" not in ASSIGN:
        await _mk_assignment(examiner_key, student_key)
    if status in ("draft", "reverted"):
        await _make_submittable(student_key)
        await _complete_pg25(student_key)
        await _submit(student_key)
        status = (await _row(TH[student_key])).status
    if status == "committee_pending":
        for fac_key in _PG25_COMMITTEE_SIGNERS.get(student_key, []):
            await _approve(TH[student_key], TOK[fac_key])
        status = "major_advisor_pending"
    if status == "major_advisor_pending":
        await _approve_ma(student_key)
        status = "hod_pending"
    if status == "hod_pending":
        await _approve(TH[student_key], TOK[hod_key])
        status = "librarian_pending"
    if status == "librarian_pending":
        await _set_library_data(TH[student_key], TOK[librarian_key])
        await _approve(TH[student_key], TOK[librarian_key])
        status = "incharge_pending"
    if status == "incharge_pending":
        await _approve(TH[student_key], TOK["incharge"])
        status = "dpgs_pending"
    if status == "dpgs_pending":
        await _approve(TH[student_key], TOK["dpgs"])
        status = "external_examiner_pending"
    if status == "external_examiner_pending":
        evals = await _evaluations(TH[student_key])
        ev = next(e for e in evals if e.assignment_id == ASSIGN[f"{examiner_key}:{student_key}"])
        r = await _evaluate(TH[student_key], ev.id, TOK[f"ex_{examiner_key}"])
        assert r.status_code == 201, r.text
        await _final(TH[student_key])
        status = "dpgs_final_pending"
    if status == "dpgs_final_pending":
        await _approve(TH[student_key], TOK["dpgs"])
    assert (await _row(TH[student_key])).status == "approved"


async def _set_status(thesis_id, status: str) -> None:
    async with AsyncSessionLocal() as db:
        (await db.get(Thesis, uuid.UUID(str(thesis_id)))).status = status
        await db.commit()


async def _create_final_thesis(student_key: str, *, unlock: bool = True) -> None:
    """The Incharge's "Send for Viva Voce" opens the Final Thesis, locked until the Viva is approved. `unlock` skips ahead for tests of later steps."""
    r = await _call("POST", f"/thesis/{TH[student_key]}/send-for-viva", TOK["incharge"])
    assert r.status_code == 201, r.text
    async with AsyncSessionLocal() as db:
        fid = (await db.execute(select(Thesis.id).where(Thesis.student_id == U[student_key], Thesis.thesis_type == "final"))).scalar_one()
    FINAL_TH[student_key] = str(fid)
    THESIS_IDS.append(fid)
    if unlock:
        await _set_status(fid, "draft")


async def _final_committee_signers(student_key: str) -> list[str]:
    return _PG25_COMMITTEE_SIGNERS.get(student_key, [])


async def _approve(sid, token, expect=200) -> httpx.Response:
    """Every stage approves with one plain call — no OTP since 2026-11-27."""
    r2 = await _call("POST", f"/thesis/{sid}/approval/approve", token, json={})
    assert r2.status_code == expect, (r2.status_code, r2.text)
    return r2


async def _revert(sid, token, remark, expect=200) -> httpx.Response:
    r = await _call("POST", f"/thesis/{sid}/approval/revert", token, json={"remark": remark})
    assert r.status_code == expect, (r.status_code, r.text)
    return r


async def _set_library_data(sid, token, percent=12.5) -> None:
    r = await _call("PATCH", f"/thesis/{sid}/library-plagiarism", token,
                    json={"plagiarism_library_percent": percent, "library_software_name": "ZZTEST Turnitin", "library_word_count": 21823})
    assert r.status_code == 200, r.text
    r = await _call("POST", f"/thesis/{sid}/library-plagiarism/report", token, files={"file": ("lib.pdf", _pdf(b"ZZTEST ORIGINAL REPORT"), "application/pdf")})
    assert r.status_code == 201, r.text


async def _advance_to(student_key: str, target_status: str, *, librarian_key="librarian1") -> None:
    """Drives a freshly-submitted Thesis through the chain up to (and including)
    reaching `target_status`, using the standard approvers."""
    sid = TH[student_key]
    order = ["major_advisor_pending", "hod_pending", "librarian_pending", "incharge_pending", "dpgs_pending",
              "external_examiner_pending", "dpgs_final_pending", "approved"]
    stage_tok = {
        "major_advisor_pending": TOK["ma1"], "hod_pending": TOK["hod1"], "librarian_pending": TOK[librarian_key],
        "incharge_pending": TOK["incharge"], "dpgs_pending": TOK["dpgs"], "dpgs_final_pending": TOK["dpgs"],
    }
    idx_target = order.index(target_status)
    for phase in order[:idx_target]:
        cur = (await _row(sid)).status
        if cur != phase:
            continue
        if phase == "librarian_pending":
            await _set_library_data(sid, stage_tok[phase])
        if phase == "major_advisor_pending":
            await _generate_cert_i(student_key)
        await _approve(sid, stage_tok[phase])


# ── setup / teardown ─────────────────────────────────────────────────────────

async def _setup() -> None:
    thesis_module.send_email = lambda to, subject, body: True
    settings.ENVIRONMENT = "development"

    async with AsyncSessionLocal() as db:
        holders = (await db.execute(text(
            "select count(*) from ams_user_role_assignments where role in "
            "('INCHARGE_ACADEMIC_CELL_PG_VETERINARY','INCHARGE_ACADEMIC_CELL_UG_VETERINARY',"
            "'INCHARGE_ACADEMIC_CELL_PG_FISHERY','INCHARGE_ACADEMIC_CELL_UG_FISHERY','DPGS','VICE_CHANCELLOR')"
        ))).scalar_one()
        if holders:
            print("STOP: a real Incharge Academic Cell / DPGS / Vice Chancellor holder exists (single-holder roles); refusing to run.")
            sys.exit(2)
        stray = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{_PFX}%")))).scalar_one()
        if stray:
            print("STOP: stray zztest_thesis_ users already exist from a previous failed run; refusing to run.")
            sys.exit(2)
        depts = (await db.execute(select(Department).where(Department.code != "LPM").order_by(Department.code).limit(2))).scalars().all()
        S["D1"], S["D2"] = depts
        S["PG"] = (await db.execute(select(Program).where(Program.code == "MVSc"))).scalar_one()
        S["PHD"] = (await db.execute(select(Program).where(Program.code == "PhD(F)"))).scalar_one()
        col = College(name=f"{_LABEL} College", code=f"ZZTH{_TAG.upper()}"[:20])
        db.add(col)
        await db.flush()
        S["COLLEGE"] = col
        admin_id = (await db.execute(select(User.id).where(User.role == UserRole.SUPER_ADMIN).limit(1))).scalar_one()
        await db.commit()
    S["ADMIN"] = admin_id
    d1, d2, pg, phd, college = S["D1"], S["D2"], S["PG"], S["PHD"], S["COLLEGE"]

    # Faculty / approvers
    await _mk_user("ma1", UserRole.FACULTY, d1, title="Dr.", designation="Professor")
    await _mk_user("ma2", UserRole.FACULTY, d1, title="Dr.", designation="Professor")   # not on any committee
    await _mk_user("ma_d2", UserRole.FACULTY, d2, title="Dr.", designation="Professor")
    await _mk_user("ma_lock", UserRole.FACULTY, d1, title="Dr.", designation="Professor")
    await _mk_user("mem_lock", UserRole.FACULTY, d1, title="Dr.", designation="Assistant Professor")
    await _mk_user("hod1", UserRole.HOD, d1, title="Dr.", designation="Professor")
    await _mk_user("hod2", UserRole.HOD, d2, title="Dr.", designation="Professor")
    await _mk_user("librarian1", UserRole.LIBRARIAN, None, title="Mr.", designation="Librarian")
    await _mk_user("librarian2", UserRole.LIBRARIAN, None, title="Ms.", designation="Librarian")
    # Incharge Academic Cell scope-split task (this revision) — `pg` (MVSc,
    # Veterinary) and `phd` (PhD(F), Fishery) students both need to be
    # visible to the same "incharge" test identity, so it's given both
    # scopes (multi-scope holding is fully supported).
    await _mk_user("incharge", UserRole.INCHARGE_ACADEMIC_CELL_PG_VETERINARY, None, title="Dr.", designation="Professor")
    async with AsyncSessionLocal() as db:
        db.add(UserRoleAssignment(user_id=U["incharge"], role=UserRole.INCHARGE_ACADEMIC_CELL_PG_FISHERY, department_id=None))
        await db.commit()
    await _mk_user("dpgs", UserRole.DPGS, None, title="Dr.", designation="Director of PG Studies")

    # Students
    for k in ("s1", "s2", "s_val", "s_noma", "s_lib1", "s_lib2", "s_revert", "s_lock", "s_zero", "s_examx"):
        await _mk_user(k, UserRole.STUDENT, d1, program=pg, college=college, roll=f"ZZTH-{k}-{_TAG}")
    await _mk_user("s_phd", UserRole.STUDENT, d1, program=phd, college=college, roll=f"ZZTH-phd-{_TAG}")
    await _mk_user("s_deptb", UserRole.STUDENT, d2, program=pg, college=college, roll=f"ZZTH-deptb-{_TAG}")
    await _mk_user("s_nopp", UserRole.STUDENT, d1, program=pg, college=college, roll=f"ZZTH-nopp-{_TAG}")
    await _mk_user("s_blank", UserRole.STUDENT, d1, program=pg, college=college, roll=f"ZZTH-blank-{_TAG}")
    # Final Thesis test subjects (this revision): s_final (solo-Major-Advisor committee, dept
    # d1) is driven all the way to an APPROVED Initial Thesis so Final Thesis creation is
    # actually reachable; s_final2 (multi-member committee, reusing ma_lock/mem_lock) is the
    # PG-25(A)/Viva multi-signer committee-approval test subject.
    await _mk_user("s_final", UserRole.STUDENT, d1, program=pg, college=college, roll=f"ZZTH-final-{_TAG}")
    await _mk_user("s_final2", UserRole.STUDENT, d1, program=pg, college=college, roll=f"ZZTH-final2-{_TAG}")

    for k in ("s1", "s2", "s_val", "s_lib1", "s_lib2", "s_revert", "s_zero", "s_examx"):
        await _mk_committee(k, "ma1")
    await _mk_committee("s_phd", "ma1")
    await _mk_committee("s_deptb", "ma_d2")
    await _mk_committee("s_lock", "ma_lock", extra=[("mem_lock", "member_major")])
    await _mk_committee("s_noma", "ma1", ma_accepted=None)
    await _mk_committee("s_blank", "ma1")
    await _mk_committee("s_final", "ma1")
    await _mk_committee("s_final2", "ma_lock", extra=[("mem_lock", "member_major")])
    # s_nopp: no PPW, no committee needed for the creation test

    for k in ("s1", "s2", "s_val", "s_noma", "s_lib1", "s_lib2", "s_revert", "s_lock", "s_zero", "s_examx", "s_phd", "s_deptb", "s_final", "s_final2"):
        await _mk_ppw(k, f"ZZTEST Research Title for {k}")
    await _mk_ppw("s_blank", "   ")   # blank/whitespace-only research_title -> creation must be rejected

    S["SA"] = await _session(admin_id)
    faculty_and_students = (
        "ma1", "ma2", "ma_d2", "ma_lock", "mem_lock", "hod1", "hod2", "librarian1", "librarian2", "incharge", "dpgs",
        "s1", "s2", "s_val", "s_noma", "s_lib1", "s_lib2", "s_revert", "s_lock", "s_zero", "s_examx", "s_phd",
        "s_deptb", "s_nopp", "s_blank", "s_final", "s_final2",
    )
    for k in faculty_and_students:
        TOK[k] = await _session(U[k])

    # Examiners
    await _mk_examiner("shared")   # will be assigned to BOTH s1 AND s_examx (cross-student authorization test)
    await _mk_examiner("phd_a")
    await _mk_examiner("phd_b")
    await _mk_examiner("final")    # dedicated to s_final/s_final2's Initial Thesis approval
    TOK["ex_shared"] = await _session(U["ex_shared"])
    TOK["ex_final"] = await _session(U["ex_final"])
    TOK["ex_phd_a"] = await _session(U["ex_phd_a"])
    TOK["ex_phd_b"] = await _session(U["ex_phd_b"])


async def _teardown() -> None:
    async with AsyncSessionLocal() as db:
        uids = select(User.id).where(User.email.like(f"%{_TAG}@%"))
        tids = (await db.execute(select(Thesis.id).where(Thesis.student_id.in_(uids)))).scalars().all()

        await db.execute(delete(AuditLog).where(AuditLog.user_id.in_(uids)))
        if "te_course" in S:
            cal_id, course_id, offering_id = S["te_course"]
            await db.execute(delete(GradeSheet).where(GradeSheet.offering_id == offering_id))
            await db.execute(delete(StudentEnrollment).where(StudentEnrollment.offering_id == offering_id))
            await db.execute(delete(CourseOffering).where(CourseOffering.id == offering_id))
            await db.execute(delete(Course).where(Course.id == course_id))
            await db.execute(delete(AcademicCalendar).where(AcademicCalendar.id == cal_id))
        # Viva Semester-filter verification (this audit) creates a real ams_course_registrations
        # row against a zztest student and a REAL (pre-existing, untouched) Semester/Calendar —
        # never the other way around; only the registration row itself is temporary.
        await db.execute(delete(CourseRegistration).where(CourseRegistration.student_id.in_(uids)))
        await db.execute(delete(Thesis).where(Thesis.id.in_(tids or [uuid.uuid4()])))  # cascades documents/cycles/stages/signatures/evaluations

        examiner_ids = (await db.execute(select(ExternalExaminer.id).where(ExternalExaminer.email.like(f"{_PFX}%")))).scalars().all()
        await db.execute(delete(ExternalExaminerAssignment).where(ExternalExaminerAssignment.examiner_id.in_(examiner_ids or [uuid.uuid4()])))
        sel_ids = (await db.execute(select(ExternalExaminerSelection.id).where(ExternalExaminerSelection.student_id.in_(uids)))).scalars().all()
        cyc_ids = (await db.execute(select(ExternalExaminerApprovalCycle.id).where(ExternalExaminerApprovalCycle.selection_id.in_(sel_ids or [uuid.uuid4()])))).scalars().all()
        await db.execute(delete(ExternalExaminerSelectionResult).where(ExternalExaminerSelectionResult.cycle_id.in_(cyc_ids or [uuid.uuid4()])))
        await db.execute(delete(ExternalExaminerProposal).where(ExternalExaminerProposal.cycle_id.in_(cyc_ids or [uuid.uuid4()])))
        await db.execute(delete(ExternalExaminerApprovalCycle).where(ExternalExaminerApprovalCycle.id.in_(cyc_ids or [uuid.uuid4()])))
        await db.execute(delete(ExternalExaminerSelection).where(ExternalExaminerSelection.id.in_(sel_ids or [uuid.uuid4()])))
        await db.execute(delete(ExternalExaminer).where(ExternalExaminer.id.in_(examiner_ids or [uuid.uuid4()])))

        ppw_ids = select(Ppw.id).where(Ppw.student_id.in_(uids))
        await db.execute(delete(Ppw).where(Ppw.id.in_(ppw_ids)))
        cids = select(AdvisoryCommittee.id).where(AdvisoryCommittee.student_id.in_(uids))
        await db.execute(delete(CommitteeMember).where(CommitteeMember.committee_id.in_(cids)))
        await db.execute(delete(AdvisoryCommittee).where(AdvisoryCommittee.student_id.in_(uids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.device_info == _DEVICE))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(uids)))
        await db.execute(delete(User).where(User.email.like(f"%{_TAG}@%")))
        await db.execute(delete(College).where(College.name.like(f"{_LABEL}%")))
        await db.commit()

    for tid in THESIS_IDS:
        shutil.rmtree(_UPLOAD_ROOT / str(tid), ignore_errors=True)
    if _UPLOAD_ROOT.exists() and not any(_UPLOAD_ROOT.iterdir()):
        _UPLOAD_ROOT.rmdir()


async def _run(name, fn):
    try:
        await fn()
        record(name, True)
    except Exception as e:  # noqa: BLE001
        import traceback; record(name, False, f"{type(e).__name__}: {e} @ {traceback.extract_tb(e.__traceback__)[-1].lineno}")


# ── tests ────────────────────────────────────────────────────────────────────

async def t_schema():
    async with AsyncSessionLocal() as db:
        for t in ("ams_theses", "ams_thesis_documents", "ams_thesis_approval_cycles",
                  "ams_thesis_approval_stages", "ams_thesis_signatures", "ams_thesis_external_evaluations"):
            assert (await db.execute(text("select count(*) from information_schema.tables where table_name=:t"), {"t": t})).scalar_one() == 1, t
        idx1 = (await db.execute(text("select indexdef from pg_indexes where indexname='uq_thesis_initial_per_student'"))).scalar_one()
        assert "UNIQUE" in idx1 and "thesis_type" in idx1 and "'initial'" in idx1, idx1
        idx2 = (await db.execute(text("select indexdef from pg_indexes where indexname='uq_thesis_one_active_cycle'"))).scalar_one()
        assert "UNIQUE" in idx2 and "active" in idx2, idx2
        enum_vals = (await db.execute(text(
            "select enumlabel from pg_enum e join pg_type t on t.oid=e.enumtypid where t.typname='ams_user_role'"
        ))).scalars().all()
        assert "LIBRARIAN" in enum_vals, enum_vals
        single_idx = (await db.execute(text("select indexdef from pg_indexes where indexname='uq_user_role_assignment_single_holder'"))).scalar_one()
        assert "LIBRARIAN" not in single_idx, "LIBRARIAN must NOT be covered by the single-holder index: " + single_idx


async def t_librarian_multi_holder():
    # A second Librarian assignment must succeed (unlike DPGS/Incharge/VC).
    r = await _call("POST", f"/auth/users/{U['ma2']}/roles", S["SA"], json={"role": "librarian"})
    assert r.status_code in (200, 201), r.text
    async with AsyncSessionLocal() as db:
        n = (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(UserRoleAssignment.role == UserRole.LIBRARIAN))).scalar_one()
    assert n >= 2, n
    # a second DPGS assignment is still refused (existing single-holder rule, unaffected by this migration)
    r = await _call("POST", f"/auth/users/{U['ma2']}/roles", S["SA"], json={"role": "dpgs"})
    assert r.status_code == 409, r.text


async def t_create_thesis():
    # no PPW at all
    r = await _call("POST", "/thesis", TOK["s_nopp"], json={})
    assert r.status_code == 400 and "PPW" in r.json()["detail"], r.text
    # PPW exists but blank research_title
    r = await _call("POST", "/thesis", TOK["s_blank"], json={})
    assert r.status_code == 400 and "PPW" in r.json()["detail"], r.text
    # happy creation: title sourced exactly from PPW.research_title
    r = await _create_thesis("s1")
    assert r.json()["title"] == f"ZZTEST Research Title for s1"
    d = await _detail(TH["s1"], TOK["s1"])
    assert d["title"] == f"ZZTEST Research Title for s1" and d["status"] == "draft" and d["thesis_type"] == "initial"
    # a second creation attempt is rejected
    r = await _call("POST", "/thesis", TOK["s1"], json={})
    assert r.status_code == 409, r.text
    # no student_id (or any id) field is client-controlled: the request schema (now that
    # `title` is an accepted body field, for the PPW-title-fallback fix) declares extra="forbid",
    # so a tampered student_id is rejected outright by validation, never silently accepted.
    r = await _call("POST", "/thesis", TOK["s2"], json={"student_id": str(U["s1"])})
    assert r.status_code == 422, r.text
    r = await _call("POST", "/thesis", TOK["s2"], json={})
    assert r.status_code == 201, r.text
    TH["s2"] = r.json()["id"]
    THESIS_IDS.append(uuid.UUID(TH["s2"]))
    assert r.json()["title"] == "ZZTEST Research Title for s2", "the thesis created is always the CALLER's own, sourced from the caller's own PPW"
    # non-students refused
    assert (await _call("POST", "/thesis", TOK["ma1"], json={})).status_code == 403


async def t_student_isolation():
    # s2's thesis was already created (as a side effect of the id-tampering probe) in t_create_thesis
    sid_a, tok_b = TH["s1"], TOK["s2"]
    assert (await _call("GET", f"/thesis/{sid_a}", tok_b)).status_code == 404
    assert (await _call("PATCH", f"/thesis/{sid_a}", tok_b, json={"abstract": "hijack"})).status_code == 404
    assert (await _call("POST", f"/thesis/{sid_a}/submit", tok_b)).status_code == 404
    r = await _upload_doc(sid_a, "thesis_file", tok_b)
    assert r.status_code == 404
    # B did not actually mutate A's thesis
    assert (await _row(sid_a)).abstract is None
    # download: use a real document id belonging to A once uploaded by A
    assert (await _upload_doc(sid_a, "thesis_file", TOK["s1"])).status_code == 201
    doc_id = (await _detail(sid_a, TOK["s1"]))["documents"]["thesis_file"]["id"]
    assert (await _call("GET", f"/thesis/{sid_a}/documents/{doc_id}/download", tok_b)).status_code == 404


def _extract_pdf_text(data: bytes) -> str:
    """A generated PDF's text lives in compressed content streams — a raw byte/latin-1 substring
    search over the file will almost never find it. Use pypdf's real text extraction instead."""
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    return "\n".join(p.extract_text() or "" for p in reader.pages)


def _pdf(body: bytes = b"dummy") -> bytes:
    # A minimal, genuinely-parseable one-page PDF (pypdf's `inspect_pdf` requires a real,
    # structurally-valid document — a bare "%PDF-" prefix is deliberately rejected elsewhere in
    # this test, so the "good" fixture here must actually parse).
    from pypdf import PdfWriter
    buf = io.BytesIO()
    w = PdfWriter()
    w.add_blank_page(width=595, height=842)
    w.write(buf)
    return buf.getvalue()


async def t_upload_validation():
    sid = TH["s1"]
    tok = TOK["s1"]
    good_docx = _docx()
    for doc_type in ("thesis_file",):   # Initial thesis file stays .docx; the student's plagiarism report is PDF (0066)
        assert (await _upload_doc(sid, doc_type, tok, data=b"%PDF-1.4\n" + b"0" * 100, filename="x.pdf", ct="application/pdf")).status_code == 400
        assert (await _upload_doc(sid, doc_type, tok, data=b"plain text", filename="x.txt", ct="text/plain")).status_code == 400
        assert (await _upload_doc(sid, doc_type, tok, data=b"MZ" + b"\x00" * 200, filename="x.docx", ct="application/vnd.openxmlformats-officedocument.wordprocessingml.document")).status_code == 400, "renamed .exe"
        assert (await _upload_doc(sid, doc_type, tok, data=b"", filename="x.docx")).status_code == 400, "empty file"
        assert (await _upload_doc(sid, doc_type, tok, data=b"PK\x03\x04" + b"\x00" * 100, filename="x.docx")).status_code == 400, "corrupt zip"
        assert (await _upload_doc(sid, doc_type, tok, data=good_docx, filename="x.docx", ct="text/plain")).status_code == 400, "wrong declared content-type"
        r = await _upload_doc(sid, doc_type, tok, data=good_docx)
        assert r.status_code == 201, (doc_type, r.text)
    # PDF-format documents (Section 5, this revision): Payment Receipt, Proceedings of the
    # Thesis Seminar, Clearance, and the Student Declaration (Annexure-I upload path).
    good_pdf = _pdf()
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 20
    for doc_type in ("payment_receipt", "seminar_proceedings", "clearance", "declaration_annexure1"):   # PDF, Word, JPG or PNG
        assert (await _upload_doc(sid, doc_type, tok, data=good_docx, filename="x.docx", ct="application/vnd.openxmlformats-officedocument.wordprocessingml.document")).status_code == 201
        assert (await _upload_doc(sid, doc_type, tok, data=png, filename="x.png", ct="image/png")).status_code == 201
        assert (await _upload_doc(sid, doc_type, tok, data=b"not an image", filename="x.jpg", ct="image/jpeg")).status_code == 400
        assert (await _upload_doc(sid, doc_type, tok, data=b"x", filename="x.exe", ct="application/octet-stream")).status_code == 400
    for doc_type in ("plagiarism_student_report",):
        assert (await _upload_doc(sid, doc_type, tok, data=good_docx, filename="x.docx", ct="application/vnd.openxmlformats-officedocument.wordprocessingml.document")).status_code == 400, "docx rejected for a PDF-only type"
    for doc_type in ("payment_receipt", "seminar_proceedings", "clearance", "declaration_annexure1", "plagiarism_student_report"):
        assert (await _upload_doc(sid, doc_type, tok, data=b"plain text", filename="x.pdf", ct="application/pdf")).status_code == 400, "renamed .txt"
        assert (await _upload_doc(sid, doc_type, tok, data=b"", filename="x.pdf", ct="application/pdf")).status_code == 400, "empty file"
        assert (await _upload_doc(sid, doc_type, tok, data=b"%PDF-1.4\n" + b"not a real pdf structure" * 5, filename="x.pdf", ct="application/pdf")).status_code == 400, "corrupt/unparseable pdf"
        assert (await _upload_doc(sid, doc_type, tok, data=good_pdf, filename="x.pdf", ct="text/plain")).status_code == 400, "wrong declared content-type"
        r = await _upload_doc(sid, doc_type, tok, data=good_pdf, filename="x.pdf", ct="application/pdf")
        assert r.status_code == 201, (doc_type, r.text)
    # Annexure-IV no longer exists as a document type at all — the generic upload endpoint
    # rejects it exactly like any other unknown type (Section 4/29: "attempts to use it are
    # rejected"), and PG25/Certificate I are system-generated only, never student-uploadable.
    for removed_or_generated in ("annexure_iv", "seminar_certificate_pg25", "certificate_i_pg27", "plagiarism_library_avfu_report"):
        assert (await _upload_doc(sid, removed_or_generated, tok, data=good_pdf, filename="x.pdf", ct="application/pdf")).status_code == 404
    # library plagiarism report (as Librarian) — same validation. s_val was already
    # fully submitted (major_advisor_pending) by t_submission_validation; advance it
    # two stages so a Librarian is actually able to act.
    await _advance_ma_hod("s_val")
    lib_tok = TOK["librarian1"]
    lsid = TH["s_val"]
    assert (await _call("POST", f"/thesis/{lsid}/library-plagiarism/report", lib_tok, files={"file": ("x.pdf", b"%PDF-1.4\n" + b"0" * 100, "application/pdf")})).status_code == 400
    assert (await _call("POST", f"/thesis/{lsid}/library-plagiarism/report", lib_tok, files={"file": ("x.pdf", b"", "application/pdf")})).status_code == 400
    assert (await _call("POST", f"/thesis/{lsid}/library-plagiarism/report", lib_tok, files={"file": ("x.docx", good_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})).status_code == 400, "original report is PDF only"
    assert (await _call("POST", f"/thesis/{lsid}/library-plagiarism/report", lib_tok, files={"file": ("x.pdf", good_pdf, "application/pdf")})).status_code == 201


async def _advance_ma_hod(student_key: str) -> None:
    """Assumes the thesis is already submitted (major_advisor_pending) and drives
    it through the Major Advisor + HOD approvals to reach librarian_pending."""
    sid = TH[student_key]
    await _approve_ma(student_key)
    await _approve(sid, TOK["hod1"])
    assert (await _row(sid)).status == "librarian_pending"


async def t_submission_validation():
    await _create_thesis("s_val")
    sid = TH["s_val"]
    tok = TOK["s_val"]
    # PG25 must be fully approved before ANY other submission validation is even reachable
    # (Section 17 — the first-checked gate); completed once, up front, so the rest of this
    # test's per-field assertions below remain meaningful.
    r = await _submit("s_val", expect=400)
    assert "PG 25" in r.json()["detail"], r.text
    await _complete_pg25("s_val")
    # no thesis_file
    r = await _submit("s_val", expect=400)
    assert "Thesis File" in r.json()["detail"], r.text
    assert (await _upload_doc(sid, "thesis_file", tok)).status_code == 201
    # no plagiarism percent
    r = await _submit("s_val", expect=400)
    assert "plagiarism percentage" in r.json()["detail"], r.text
    assert (await _call("PATCH", f"/thesis/{sid}", tok, json={"plagiarism_student_percent": 3.5})).status_code == 200
    # no plagiarism software name
    r = await _submit("s_val", expect=400)
    assert "software name" in r.json()["detail"], r.text
    long_name = "ZZTEST Software " * 70   # no length limit on typed inputs
    r = await _call("PATCH", f"/thesis/{sid}", tok, json={"plagiarism_software_name": long_name})
    assert r.status_code == 200 and r.json()["plagiarism_software_name"] == long_name, r.text
    assert (await _call("PATCH", f"/thesis/{sid}", tok, json={"plagiarism_software_name": "ZZTEST Software"})).status_code == 200
    # the student no longer uploads a plagiarism report (only % and software name)
    # Initial Thesis has no abstract (0066): it cannot be entered and is not required
    r = await _call("PATCH", f"/thesis/{sid}", tok, json={"abstract": "ZZTEST abstract."})
    assert r.status_code == 400 and "Final Thesis" in r.json()["detail"], r.text
    assert (await _detail(sid, tok))["abstract"] is None
    # no accepted Major Advisor -> `ma1`'s committee membership for s_noma has `accepted=None`,
    # so `_my_ma_membership` (accepted == True only) never resolves it -> ma1 cannot even START
    # PG25 for this student (404, indistinguishable from "not your advisee") -> PG25 can never
    # be completed -> the submission gate (Section 11/17) blocks submission. The underlying
    # business rule (an unaccepted Major Advisor blocks progress) is still exercised, just
    # surfaced at the PG25 step instead of the old direct submission-time message.
    await _create_thesis("s_noma")
    await _make_submittable("s_noma")
    r = await _call("POST", f"/thesis/{TH['s_noma']}/pg25/satisfactory", TOK["ma1"])
    assert r.status_code == 404, r.text
    r = await _submit("s_noma", expect=400)
    assert "PG 25" in r.json()["detail"], r.text
    # a fully complete submission succeeds and seeds exactly 6 stages, in order
    r = await _submit("s_val", expect=200)
    assert r.json()["status"] == "major_advisor_pending"
    cyc = (await _cycles(sid))[-1]
    stages = await _stages(cyc.id)
    assert [s.stage_type for s in stages] == ["major_advisor", "hod", "librarian", "incharge_academic_cell", "dpgs", "dpgs_final"]
    assert [s.sequence for s in stages] == [1, 2, 3, 4, 5, 6]
    assert all(s.status == "pending" for s in stages)
    # cannot re-submit while under approval
    assert (await _submit("s_val", expect=400))


async def t_full_approval_chain():
    """s1: thesis_file+docs already uploaded by t_upload_validation; drive it
    through the full chain, PG (single examiner)."""
    sid = TH["s1"]
    await _mk_assignment("shared", "s1")
    if (await _row(sid)).status == "draft":
        await _make_submittable("s1")
        await _complete_pg25("s1")
        await _submit("s1")
    # major advisor
    assert (await _row(sid)).status == "major_advisor_pending"
    await _approve_ma("s1")
    assert (await _row(sid)).status == "hod_pending"
    # hod (same department)
    await _approve(sid, TOK["hod1"])
    assert (await _row(sid)).status == "librarian_pending"
    # librarian: approving BEFORE entering plagiarism data is rejected
    r = await _approve(sid, TOK["librarian1"], expect=400)
    assert "plagiarism" in r.json()["detail"].lower(), r.text
    # all three values are required; bad values rejected
    lib = lambda body: _call("PATCH", f"/thesis/{sid}/library-plagiarism", TOK["librarian1"], json=body)
    assert (await lib({"plagiarism_library_percent": 8.0})).status_code == 422
    assert (await lib({"plagiarism_library_percent": 8.0, "library_software_name": "  ", "library_word_count": 100})).status_code == 400
    assert (await lib({"plagiarism_library_percent": 8.0, "library_software_name": "Turnitin", "library_word_count": 0})).status_code == 400
    assert (await lib({"plagiarism_library_percent": 101, "library_software_name": "Turnitin", "library_word_count": 100})).status_code == 400
    assert (await lib({"plagiarism_library_percent": 8.0, "library_software_name": "ZZTEST Turnitin " * 70, "library_word_count": 100})).status_code == 200
    # entering the data does NOT itself advance the stage
    assert (await lib({"plagiarism_library_percent": 8.0, "library_software_name": " ZZTEST Turnitin ", "library_word_count": 21823})).status_code == 200
    assert (await _row(sid)).status == "librarian_pending"
    r = await _approve(sid, TOK["librarian1"], expect=400)
    assert "original plagiarism report" in r.json()["detail"], "the original report must be uploaded too"
    await _call("POST", f"/thesis/{sid}/library-plagiarism/report", TOK["librarian1"], files={"file": ("turnitin.pdf", _pdf(), "application/pdf")})
    assert (await _row(sid)).status == "librarian_pending"
    # live, unsigned Annexure-V preview from the saved values — Librarian only, never stored
    r = await _call("GET", f"/thesis/{sid}/library-plagiarism/preview", TOK["librarian1"])
    assert r.status_code == 200 and r.content[:5] == b"%PDF-", r.text
    ptext = " ".join(_extract_pdf_text(r.content).split())
    assert "ZZTEST Turnitin" in ptext and "8%" in ptext and "21823" in ptext and "Pending" in ptext and "Signed" not in ptext, ptext[:500]
    for k in ("s1", "dpgs", "hod1", "ma1"):
        assert (await _call("GET", f"/thesis/{sid}/library-plagiarism/preview", TOK[k])).status_code == 403, k
    assert (await _detail(sid, TOK["dpgs"]))["documents"]["plagiarism_library_avfu_report"] is None, "preview is not stored"
    assert (await _call("GET", f"/thesis/{TH['s_noma']}/library-plagiarism/preview", TOK["librarian1"])).status_code == 400, "only at the Librarian stage"
    # no approval asks for an OTP any more: the OTP endpoint is gone
    assert (await _call("GET", f"/thesis/{sid}/approval/otp", TOK["librarian1"])).status_code in (404, 405)
    await _approve(sid, TOK["librarian1"])
    assert (await _row(sid)).status == "incharge_pending"
    # ... which generated the AVFU Annexure-V report: confidential, tied to this cycle, original kept separately
    d = await _detail(sid, TOK["dpgs"])
    assert d["library_software_name"] == "ZZTEST Turnitin" and d["library_word_count"] == 21823
    gen, orig = d["documents"]["plagiarism_library_avfu_report"], d["documents"]["plagiarism_library_report"]
    assert gen and orig and gen["id"] != orig["id"] and orig["original_filename"] == "turnitin.pdf"
    r = await _call("GET", f"/thesis/{sid}/documents/{gen['id']}/download", TOK["dpgs"])
    assert r.status_code == 200 and r.content[:5] == b"%PDF-"
    text_ = " ".join(_extract_pdf_text(r.content).split())
    for expected in ("Annexure-V", "ASSAM VETERINARY AND FISHERY UNIVERSITY", "Format for forwarding a Thesis/Dissertation to DPGS for Evaluation",
                     "ZZTEST Turnitin", "8%", "21823", "Plagiarism Checking Authority", "Signed", "IST"):
        assert expected in text_, (expected, text_[:600])
    assert "Assam Agricultural" not in text_ and "AAU" not in text_ and "Jorhat" not in text_
    assert (await _call("GET", f"/thesis/{sid}/documents/{gen['id']}/download", TOK["s1"])).status_code == 200, "visible to the student once the Librarian approved"
    assert (await _detail(sid, TOK["s1"]))["plagiarism_library_percent"] == 8.0, "the student still sees the percentage"
    await _approve(sid, TOK["incharge"])
    assert (await _row(sid)).status == "dpgs_pending"
    # dpgs approves -> external_examiner_pending, creates evaluation rows for every ACTIVE assignment
    await _approve(sid, TOK["dpgs"])
    assert (await _row(sid)).status == "external_examiner_pending"
    evals = await _evaluations(sid)
    assert len(evals) == 1 and evals[0].status == "pending"
    S["s1_eval_id"] = str(evals[0].id)
    # examiner submits report + marks + bill -> everything goes to the Incharge
    assert (await _evaluate(sid, evals[0].id, TOK["ex_shared"], answers={"I.1": "only one"})).status_code == 422, "every question is required"
    assert (await _evaluate(sid, evals[0].id, TOK["ex_shared"], marks="101")).status_code == 422
    r = await _evaluate(sid, evals[0].id, TOK["ex_shared"])
    assert r.status_code == 201 and r.json()["status"] == "submitted", r.text
    assert (await _row(sid)).status == "incharge_final_pending"
    assert (await _call("POST", f"/thesis/{sid}/final-gradesheet", TOK["dpgs"])).status_code == 403
    inbox = (await _call("GET", "/thesis/pending-approvals", TOK["incharge"])).json()
    assert any(x["thesis_id"] == str(sid) and x["acting_as"] == "Final Gradesheet" for x in inbox)
    assert await _final(sid) == 92.0
    assert (await _row(sid)).status == "dpgs_final_pending"
    # dpgs final approval -> approved, evaluation approved
    d = await _approve(sid, TOK["dpgs"])
    assert d.json()["status"] == "approved"
    final = (await _evaluations(sid))[0]
    assert final.status == "approved" and final.dpgs_approved_at is not None


async def t_dpgs_zero_assignments_rejected():
    await _create_thesis("s_zero")
    await _make_submittable("s_zero")
    await _complete_pg25("s_zero")
    await _submit("s_zero")
    await _advance_to("s_zero", "dpgs_pending")
    r = await _approve(TH["s_zero"], TOK["dpgs"], expect=400)
    assert "External Examiner" in r.json()["detail"], r.text
    assert (await _row(TH["s_zero"])).status == "dpgs_pending"


async def t_multi_examiner_phd():
    await _create_thesis("s_phd")
    await _mk_assignment("phd_a", "s_phd")
    await _mk_assignment("phd_b", "s_phd")
    await _make_submittable("s_phd")
    await _complete_pg25("s_phd")
    await _submit("s_phd")
    await _advance_to("s_phd", "dpgs_pending")
    pre = (await _detail(TH["s_phd"], TOK["dpgs"]))["external_report"]      # VC-selected examiners are visible to DPGS BEFORE it sends the thesis for evaluation
    assert len(pre) == 2 and {r["status"] for r in pre} == {"assigned"} and all(r["name"] for r in pre), pre
    assert "external_report" not in await _detail(TH["s_phd"], TOK["hod1"])
    await _approve(TH["s_phd"], TOK["dpgs"])
    sid = TH["s_phd"]
    assert (await _row(sid)).status == "external_examiner_pending"
    evals = await _evaluations(sid)
    assert len(evals) == 2
    ev_a = next(e for e in evals if e.assignment_id == ASSIGN["phd_a:s_phd"])
    ev_b = next(e for e in evals if e.assignment_id == ASSIGN["phd_b:s_phd"])
    offering_id = await _mk_thesis_evaluation_course("s_phd")
    # only one examiner submits: status stays external_examiner_pending
    docx = {"file": ("marked.docx", _docx(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")}
    assert (await _call("POST", f"/thesis/{sid}/evaluations/{ev_a.id}/evaluated-thesis", TOK["ex_phd_a"], files=docx)).status_code == 201
    r = await _evaluate(sid, ev_a.id, TOK["ex_phd_a"], marks="92")
    assert r.status_code == 201, r.text
    assert (await _row(sid)).status == "external_examiner_pending", "must wait for BOTH examiners"
    # cannot submit twice
    assert (await _evaluate(sid, ev_a.id, TOK["ex_phd_a"])).status_code == 400
    # a thesis awaiting examiners stays viewable from the approvers' own list (it is no longer at their stage)
    for who in ("hod1", "incharge", "dpgs"):
        listed = (await _call("GET", "/thesis/all", TOK[who])).json()
        assert any(x["thesis_id"] == str(sid) for x in listed), who
    assert not any(x["thesis_id"] == str(sid) for x in (await _call("GET", "/thesis/all", TOK["hod2"])).json()), "another department's HOD does not see it"
    rows = (await _detail(sid, TOK["incharge"]))["external_report"]
    assert {r["id"] for r in rows if r["can_submit"]} == {str(ev_b.id)}, rows
    assert (await _evaluate(sid, ev_b.id, TOK["hod1"])).status_code == 403, "only the examiner or an Incharge"
    assert (await _evaluate(sid, ev_b.id, TOK["dpgs"])).status_code == 403
    # the Incharge does the second examiner's work (sent outside AMS)
    r = await _evaluate(sid, ev_b.id, TOK["incharge"], marks="81")
    assert r.status_code == 201, r.text
    assert (await _evaluate(sid, ev_b.id, TOK["incharge"])).status_code == 400, "only once"
    assert (await _row(sid)).status == "incharge_final_pending"
    # a report submitted before the forms existed has no marks: the average is refused until the Incharge enters them
    async with AsyncSessionLocal() as db:
        legacy = await db.get(ThesisExternalEvaluation, ev_b.id)
        legacy.marks, legacy.report_form = None, None
        await db.commit()
    assert (await _call("POST", f"/thesis/{sid}/final-gradesheet", TOK["incharge"])).status_code == 400
    assert (await _evaluate(sid, ev_b.id, TOK["incharge"], marks="81")).status_code == 201
    base = f"/thesis/{sid}/evaluations"
    report = await _pdf_of(f"{base}/{ev_b.id}/documents/report", TOK["incharge"])
    assert "PG-29" in report and "on behalf of the examiner" in report and "Yes IX.1" in report and "ASSAM VETERINARY" in report
    own = await _pdf_of(f"{base}/{ev_a.id}/documents/gradesheet", TOK["ex_phd_a"])
    assert "92.00" in own and "9.200" in own and "Pass" in own and "on behalf" not in own
    # bank details typed in by one Incharge are not shown to a different one
    assert (await _call("GET", f"{base}/{ev_b.id}/documents/bill", TOK["incharge"])).status_code == 200
    async with AsyncSessionLocal() as db:
        row = await db.get(ThesisExternalEvaluation, ev_b.id)
        typed_by, row.entered_by = row.entered_by, U["dpgs"]
        await db.commit()
    assert (await _call("GET", f"{base}/{ev_b.id}/documents/bill", TOK["incharge"])).status_code == 404
    assert (await _call("GET", f"{base}/{ev_b.id}/documents/bill", TOK["dpgs"])).status_code == 200
    async with AsyncSessionLocal() as db:
        (await db.get(ThesisExternalEvaluation, ev_b.id)).entered_by = typed_by
        await db.commit()
    # Appointment number: typed in by the Incharge only, then printed on the bill
    ap = f"{base}/{ev_a.id}/appointment-no"
    for who in ("dpgs", "hod1", "ma1", "ex_phd_b"):
        assert (await _call("PATCH", ap, TOK[who], json={"appointment_no": "X"})).status_code == 403, who
    assert (await _call("PATCH", ap, TOK["incharge"], json={"appointment_no": "   "})).status_code == 422
    assert (await _call("PATCH", ap, TOK["incharge"], json={"appointment_no": " AVFU/EXT/2026/17 "})).status_code == 200
    bill = await _pdf_of(f"{base}/{ev_a.id}/documents/bill", TOK["dpgs"])
    assert "AVFU/EXT/2026/17" in bill, "appointment number printed on the bill"
    assert "Rs. 3000" in bill and "30252302863" in bill and "SBIN0003776" in bill
    for kind in ("gradesheet", "bill", "report"):
        for who in ("hod1", "ma1", "s_phd"):
            assert (await _call("GET", f"{base}/{ev_a.id}/documents/{kind}", TOK[who])).status_code == 404, (kind, who)
    assert (await _call("GET", f"{base}/{ev_a.id}/documents/bill", TOK["ex_phd_b"])).status_code == 404, "another examiner never sees a bill"
    assert (await _call("GET", f"{base}/{ev_a.id}/evaluated-thesis", TOK["incharge"])).status_code == 200
    assert await _final(sid) == 86.5
    assert (await _row(sid)).status == "dpgs_final_pending"
    assert "86.50" in await _pdf_of(f"/thesis/{sid}/final-gradesheet", TOK["dpgs"])
    await _approve(sid, TOK["dpgs"])
    assert (await _row(sid)).status == "approved"
    evals = await _evaluations(sid)
    assert all(e.status == "approved" for e in evals)
    async with AsyncSessionLocal() as db:     # the final marks entered the Thesis Evaluation course, where result compilation reads them
        entry, sheet = (await db.execute(select(GradeEntry, GradeSheet).join(GradeSheet, GradeSheet.id == GradeEntry.sheet_id)
                                         .where(GradeSheet.offering_id == offering_id))).one()
        assert sheet.status == "approved" and entry.student_id == U["s_phd"] and float(entry.marks_percent) == 86.5 and entry.grade_points == 8.65


_STAGE_ORDER = ["major_advisor", "hod", "librarian", "incharge_academic_cell", "dpgs", "dpgs_final"]


async def t_revert_matrix():
    plan = [
        ("major_advisor_pending", "ma1", "major_advisor", []),
        ("hod_pending", "hod1", "hod", ["ma1"]),
        ("librarian_pending", "librarian1", "librarian", ["ma1", "hod1"]),
        ("incharge_pending", "incharge", "incharge_academic_cell", ["ma1", "hod1", "librarian1"]),
        ("dpgs_pending", "dpgs", "dpgs", ["ma1", "hod1", "librarian1", "incharge"]),
    ]
    for n, (phase, reverter_key, stage_type, before) in enumerate(plan, start=1):
        if n == 1:
            await _create_thesis("s_revert")
            await _complete_pg25("s_revert")   # PG25 happens ONCE, independent of resubmission cycles
        await _make_submittable("s_revert")
        await _submit("s_revert")
        sid = TH["s_revert"]
        d = await _detail(sid, TOK["s_revert"])
        assert d["status"] == "major_advisor_pending"
        for who in before:
            if who == "librarian1":
                await _set_library_data(sid, TOK["librarian1"])
            if who == "ma1":
                await _generate_cert_i("s_revert", "ma1")
            await _approve(sid, TOK[who])
        assert (await _row(sid)).status == phase
        # a remark is required
        assert (await _call("POST", f"/thesis/{sid}/approval/revert", TOK[reverter_key], json={"remark": ""})).status_code in (400, 422)
        remark = f"ZZTEST revert remark {n} by {stage_type}"
        await _revert(sid, TOK[reverter_key], remark)
        d = await _detail(sid, TOK["s_revert"])
        assert d["status"] == "reverted" and d["can_edit"] is True
        ri = d["revert_info"]
        assert ri["remark"] == remark and ri["role"] == thesis_module._STAGE_ROLE_LABELS[stage_type]
        cyc = (await _cycles(sid))[-1]
        stages = await _stages(cyc.id)
        reverted_stage = next(s for s in stages if s.status == "reverted")
        assert reverted_stage.stage_type == stage_type
        others_after = [s for s in stages if s.id != reverted_stage.id and _STAGE_ORDER.index(s.stage_type) > _STAGE_ORDER.index(stage_type)]
        assert all(s.status == "cancelled" for s in others_after), [(s.stage_type, s.status) for s in others_after]
        # nobody can approve a reverted thesis; the reverter cannot revert twice
        assert (await _call("POST", f"/thesis/{sid}/approval/approve", TOK[reverter_key], json={})).status_code == 403


async def t_dpgs_final_revert_rejected():
    """No revert path exists for the dpgs_final stage."""
    key = "s_zero"  # already exists and is stuck at dpgs_pending (zero assignments) from an earlier test
    sid = TH[key]
    assert (await _row(sid)).status == "dpgs_pending"
    await _mk_assignment("shared", key)
    await _approve(sid, TOK["dpgs"])
    assert (await _row(sid)).status == "external_examiner_pending"
    ev = (await _evaluations(sid))[0]
    r = await _evaluate(sid, ev.id, TOK["ex_shared"])
    assert r.status_code == 201, r.text
    await _final(sid)
    assert (await _row(sid)).status == "dpgs_final_pending"
    r = await _call("POST", f"/thesis/{sid}/approval/revert", TOK["dpgs"], json={"remark": "ZZTEST try to revert final"})
    assert r.status_code == 400, r.text
    assert (await _row(sid)).status == "dpgs_final_pending", "revert must not have taken effect"
    await _approve(sid, TOK["dpgs"])
    assert (await _row(sid)).status == "approved"


async def t_librarian_mechanics():
    # multiple different librarians can each act on different pending-librarian theses
    await _create_thesis("s_lib1")
    await _create_thesis("s_lib2")
    for k in ("s_lib1", "s_lib2"):
        await _make_submittable(k)
        await _complete_pg25(k)
        await _submit(k)
        await _approve_ma(k)
        await _approve(TH[k], TOK["hod1"])
        assert (await _row(TH[k])).status == "librarian_pending"
    await _set_library_data(TH["s_lib1"], TOK["librarian1"])
    # hidden from the student until the Librarian approves
    assert (await _detail(TH["s_lib1"], TOK["s_lib1"]))["documents"]["plagiarism_library_report"] is None
    await _approve(TH["s_lib1"], TOK["librarian1"])
    assert (await _row(TH["s_lib1"])).status == "incharge_pending"
    await _set_library_data(TH["s_lib2"], TOK["librarian2"])
    await _approve(TH["s_lib2"], TOK["librarian2"])
    assert (await _row(TH["s_lib2"])).status == "incharge_pending"

    # a non-Librarian role attempting Librarian-only endpoints is rejected
    probe_sid = TH["s_zero"]
    for tok in (TOK["ma1"], TOK["hod1"], TOK["incharge"], TOK["dpgs"], TOK["s1"]):
        assert (await _call("PATCH", f"/thesis/{probe_sid}/library-plagiarism", tok, json={"plagiarism_library_percent": 1, "library_software_name": "x", "library_word_count": 1})).status_code == 403
        assert (await _call("POST", f"/thesis/{probe_sid}/library-plagiarism/report", tok, files={"file": ("x.pdf", _pdf(), "application/pdf")})).status_code == 403
    # a Librarian acting when the thesis is NOT at the librarian stage is rejected (400)
    assert (await _call("PATCH", f"/thesis/{probe_sid}/library-plagiarism", TOK["librarian1"], json={"plagiarism_library_percent": 1, "library_software_name": "x", "library_word_count": 1})).status_code == 400


async def t_confidentiality_library_report():
    sid = TH["s_lib1"]
    d = await _detail(sid, TOK["s_lib1"])
    assert d["plagiarism_library_percent"] == 12.5
    doc_id = d["documents"]["plagiarism_library_report"]["id"]
    assert (await _call("GET", f"/thesis/{sid}/documents/{doc_id}/download", TOK["s_lib1"])).status_code == 200  # visible after approval
    for tok in (TOK["ma1"], TOK["hod1"], TOK["librarian1"], TOK["incharge"], TOK["dpgs"]):
        r = await _call("GET", f"/thesis/{sid}/documents/{doc_id}/download", tok)
        assert r.status_code == 200, r.text


async def t_confidentiality_external_report():
    sid = TH["s1"]  # already approved with one evaluation
    # approved, but not yet sent for Viva Voce: nothing below the Incharge (what they see after sending is in the Final Thesis classification test)
    d = await _detail(sid, TOK["s1"])
    assert "external_report" not in d and d["external_evaluation_completed"] is True
    for tok in (TOK["ma1"], TOK["hod1"], TOK["librarian1"]):
        body = await _detail(sid, tok)
        assert "external_report" not in body, (tok, body.keys())
        assert body["external_evaluation_completed"] is True
    body = await _detail(sid, TOK["incharge"])      # the Incharge records reports sent outside AMS, so it sees which examiners are pending
    assert len(body["external_report"]) == 1 and body["external_evaluation_completed"] is True
    for tok in (TOK["dpgs"], S["SA"]):
        body = await _detail(sid, tok)
        assert "external_report" in body and len(body["external_report"]) == 1

    # before approval: key genuinely ABSENT (not null/empty) for student and non-DPGS approvers
    await _create_thesis("s_examx")
    await _mk_assignment("shared", "s_examx")
    await _make_submittable("s_examx")
    assert (await _upload_doc(TH["s_examx"], "seminar_proceedings", TOK["s_examx"], data=_pdf(), filename="p.pdf", ct="application/pdf")).status_code == 201
    await _complete_pg25("s_examx")
    await _submit("s_examx")
    await _advance_to("s_examx", "dpgs_pending")
    await _approve(TH["s_examx"], TOK["dpgs"])
    sid2 = TH["s_examx"]
    d2 = await _detail(sid2, TOK["s_examx"])
    assert "external_report" not in d2 and d2["external_evaluation_completed"] is False
    for tok in (TOK["ma1"], TOK["hod1"], TOK["librarian1"]):
        body = await _detail(sid2, tok)
        assert "external_report" not in body
    assert [r["can_submit"] for r in (await _detail(sid2, TOK["incharge"]))["external_report"]] == [True]
    # the tracker names the pending examiner only from the Incharge upwards
    for who, named in (("s_examx", False), ("ma1", False), ("hod1", False), ("dpgs", True)):
        holders = (await _call("GET", f"/requests/thesis/{sid2}", TOK[who])).json()["current_holders"]
        assert (holders != ["External Examiner"]) is named, (who, holders)
    # DPGS always sees the full list, even pending
    body = await _detail(sid2, TOK["dpgs"])
    assert "external_report" in body and len(body["external_report"]) == 1 and body["external_report"][0]["status"] == "pending"


async def t_examiner_access_and_cross_student_authorization():
    """`shared` examiner has a real, ACTIVE assignment for BOTH s1 (approved) and
    s_examx (external_examiner_pending). Verify view/download scope, own-report
    upload, and that a mismatched thesis/evaluation pairing is blocked even though
    the examiner genuinely has a legitimate assignment on both sides."""
    sid_x = TH["s_examx"]
    ev_x = (await _evaluations(sid_x))[0]
    # can view
    d = await _call("GET", f"/thesis/{sid_x}", TOK["ex_shared"])
    assert d.status_code == 200, d.text
    body = d.json()
    assert set(body["documents"].keys()) == {"thesis_file", "plagiarism_student_report", "plagiarism_library_report"}
    # download allowed docs; the 4 administrative-only document types are not even
    # listed in an examiner's `documents` dict (asserted above) — confirm attempting
    # to download one directly by its real id (resolved via an authorized viewer) 404s
    tf_id = (await _detail(sid_x, TOK["dpgs"]))["documents"]["thesis_file"]["id"]
    assert (await _call("GET", f"/thesis/{sid_x}/documents/{tf_id}/download", TOK["ex_shared"])).status_code == 200
    seminar_id = (await _detail(sid_x, TOK["dpgs"]))["documents"]["seminar_proceedings"]["id"]
    assert (await _call("GET", f"/thesis/{sid_x}/documents/{seminar_id}/download", TOK["ex_shared"])).status_code == 404
    # own-report upload already exercised in t_full_approval_chain / t_multi_examiner_phd

    # cross-student block: s1's evaluation id against s_examx's thesis id, and vice versa
    sid_a = TH["s1"]
    ev_a_id = S["s1_eval_id"]
    r = await _evaluate(sid_x, ev_a_id, TOK["ex_shared"])
    assert r.status_code == 404, r.text
    r = await _evaluate(sid_a, ev_x.id, TOK["ex_shared"])
    assert r.status_code == 404, r.text
    # an examiner with NO assignment for a thesis is blocked from viewing/uploading entirely
    r = await _call("GET", f"/thesis/{sid_a}", TOK["ex_phd_a"])
    assert r.status_code == 404, r.text
    r = await _evaluate(sid_a, ev_a_id, TOK["ex_phd_a"])
    assert r.status_code == 404, r.text
    # uploading before external_examiner_pending, and double-submission, are already
    # exercised end-to-end in t_multi_examiner_phd.


async def t_department_isolation():
    await _create_thesis("s_deptb")
    await _make_submittable("s_deptb")
    await _complete_pg25("s_deptb")
    await _submit("s_deptb")
    await _approve_ma("s_deptb")
    sid = TH["s_deptb"]
    assert (await _row(sid)).status == "hod_pending"
    # HOD-A (D1) cannot act on / see a D2 student's thesis
    assert (await _call("POST", f"/thesis/{sid}/approval/approve", TOK["hod1"], json={"otp": "1"})).status_code == 403
    inbox = (await _call("GET", "/thesis/pending-approvals", TOK["hod1"])).json()
    assert sid not in [r["thesis_id"] for r in inbox]
    # HOD-B (D2) can
    inbox2 = (await _call("GET", "/thesis/pending-approvals", TOK["hod2"])).json()
    assert sid in [r["thesis_id"] for r in inbox2]
    await _approve(sid, TOK["hod2"])
    assert (await _row(sid)).status == "librarian_pending"
    # a Major Advisor not on the committee cannot act
    assert (await _call("POST", f"/thesis/{sid}/approval/approve", TOK["ma2"], json={"otp": "1"})).status_code == 403


async def t_idor_and_tampering():
    sid = TH["s1"]
    other_sid = TH["s_deptb"]
    # foreign document_id
    doc_id_other = (await _detail(other_sid, TOK["dpgs"]))["documents"]["thesis_file"]["id"]
    assert (await _call("GET", f"/thesis/{sid}/documents/{doc_id_other}/download", TOK["dpgs"])).status_code == 404
    # foreign thesis_id
    assert (await _call("GET", f"/thesis/{uuid.uuid4()}", TOK["dpgs"])).status_code == 404
    assert (await _call("POST", f"/thesis/{uuid.uuid4()}/approval/approve", TOK["dpgs"], json={})).status_code in (403, 404)
    # query-parameter tampering has zero effect
    base = await _detail(sid, TOK["dpgs"])
    r = await _call("GET", f"/thesis/{sid}?debug=1&include_report=true&student_id={U['s_deptb']}", TOK["dpgs"])
    assert r.status_code == 200 and r.json() == base
    # body role injection rejected via extra=forbid
    assert (await _call("PATCH", f"/thesis/{sid}", TOK["s1"], json={"abstract": "x", "role": "dpgs"})).status_code == 422
    assert (await _call("PATCH", f"/thesis/{TH['s_lib1']}/library-plagiarism", TOK["librarian1"], json={"plagiarism_library_percent": 1, "role": "dpgs"})).status_code == 422
    assert (await _call("POST", f"/thesis/{sid}/approval/approve", TOK["dpgs"], json={"otp": "1", "role": "dpgs"})).status_code == 422
    assert (await _call("POST", f"/thesis/{sid}/approval/revert", TOK["dpgs"], json={"remark": "x", "role": "dpgs"})).status_code == 422


async def t_major_advisor_committee_lock():
    committee_id = COMMITTEE["s_lock"]
    # s_lock's Thesis was already created by `t_pg25_committee_multi_signer_and_department_isolation`
    # (which needed it to exercise the multi-signer PG25 committee flow); `_complete_pg25` is
    # idempotent and simply confirms the already-approved state here.
    await _make_submittable("s_lock")
    await _complete_pg25("s_lock")
    await _submit("s_lock")
    sid = TH["s_lock"]
    lock_msg_fragment = "Initial Thesis"

    # Advisory Committee stage comes FIRST (0066): every non-MA member, no OTP, then the Major Advisor
    assert (await _row(sid)).status == "committee_pending"
    stages = await _stages((await _cycles(sid))[-1].id)
    assert [s.stage_type for s in stages] == ["committee_member", "major_advisor", "hod", "librarian", "incharge_academic_cell", "dpgs", "dpgs_final"]
    assert stages[0].assignee_id == U["mem_lock"]
    assert (await _call("POST", f"/thesis/{sid}/approval/approve", TOK["ma_lock"], json={})).status_code == 403, "MA waits for the committee"
    assert (await _call("POST", f"/thesis/{sid}/approval/approve", TOK["hod1"], json={})).status_code == 403
    inbox = (await _call("GET", "/thesis/pending-approvals", TOK["mem_lock"])).json()
    row = next(r for r in inbox if r["thesis_id"] == sid)
    assert "requires_otp" not in row and row["thesis_type"] == "initial" and row["acting_as"] != "Major Advisor", row
    # a committee member may revert to the student; resubmission restarts at the committee
    await _revert(sid, TOK["mem_lock"], "ZZTEST committee member revert")
    assert (await _row(sid)).status == "reverted"
    await _submit("s_lock")
    assert (await _row(sid)).status == "committee_pending" and len(await _cycles(sid)) == 2

    # unauthorized callers still get their normal 403 first — a role-gated dependency
    # (never HOD/Super Admin) rejects before the lock check is ever reached
    r = await _call("POST", f"/research/committees/{committee_id}/reassign-major-advisor", TOK["ma2"], json={"major_advisor_id": str(U["mem_lock"])})
    assert r.status_code == 403 and "Thesis" not in r.text, r.text

    r = await _call("POST", f"/research/committees/{committee_id}/reassign-major-advisor", S["SA"], json={"major_advisor_id": str(U["mem_lock"])})
    assert r.status_code == 409 and lock_msg_fragment in r.json()["detail"], r.text
    r = await _call("POST", f"/research/committees/{committee_id}/members", S["SA"], json={"faculty_id": str(U["ma2"]), "role": "member_minor"})
    assert r.status_code == 409 and lock_msg_fragment in r.json()["detail"], r.text
    r = await _call("DELETE", f"/research/committees/{committee_id}/members/{MEMBER['s_lock:mem_lock']}", S["SA"])
    assert r.status_code == 409 and lock_msg_fragment in r.json()["detail"], r.text

    # release the lock via revert -> lock is gone
    await _approve(sid, TOK["mem_lock"])
    assert (await _row(sid)).status == "major_advisor_pending", "all committee members approved -> Major Advisor"
    await _approve_ma("s_lock")
    await _revert(sid, TOK["hod1"], "ZZTEST release the MA lock")
    assert (await _cycles(sid))[-1].status == "reverted"
    r = await _call("DELETE", f"/research/committees/{committee_id}/members/{MEMBER['s_lock:mem_lock']}", S["SA"])
    assert r.status_code == 204, r.text

    # the lock also releases once a (separate) thesis reaches full approval
    sid_done = TH["s_zero"]
    assert (await _row(sid_done)).status == "approved"
    assert (await _cycles(sid_done))[-1].status != "active"


async def t_declaration_generate_and_upload():
    """Section 6/7, 29: Generate produces a real PDF with dynamic student/advisor data and no
    AAU branding; Generate and Upload occupy the SAME `declaration_annexure1` slot (versions of
    one document, not two separate concepts)."""
    sid = TH["s2"]
    tok = TOK["s2"]
    assert (await _call("POST", f"/thesis/{sid}/declaration/generate", tok, json={"plagiarism_software_name": "  "})).status_code == 400
    r = await _call("POST", f"/thesis/{sid}/declaration/generate", tok, json={"plagiarism_student_percent": 7, "plagiarism_software_name": "ZZTEST Turnitin"})
    assert r.status_code == 201, r.text
    assert (await _detail(sid, tok))["plagiarism_software_name"] == "ZZTEST Turnitin"
    v1 = r.json()["version"]
    doc_id = (await _detail(sid, tok))["documents"]["declaration_annexure1"]["id"]
    dl = await _call("GET", f"/thesis/{sid}/documents/{doc_id}/download", tok)
    assert dl.status_code == 200 and dl.headers["content-type"] == "application/pdf"
    body_text = _extract_pdf_text(dl.content)
    assert "ZZTEST" in body_text.upper() and "S2" in body_text.upper(), "generated PDF should embed the real student name, not a hard-coded example"
    assert "assam agricultural university" not in body_text.lower(), "no AAU branding may leak into a generated AVFU document"
    assert "assam veterinary" in body_text.lower(), "AVFU's own established university name must appear"
    # Upload occupies the SAME logical slot as a new version
    r2 = await _upload_doc(sid, "declaration_annexure1", tok, data=_pdf(), filename="mine.pdf", ct="application/pdf")
    assert r2.status_code == 201 and r2.json()["version"] == v1 + 1, "Upload must version the SAME declaration_annexure1 slot Generate uses"
    # non-owner cannot generate on another student's thesis
    assert (await _call("POST", f"/thesis/{TH['s1']}/declaration/generate", TOK["s2"])).status_code == 404


async def t_pg25_ma_driven_lifecycle_and_idor():
    """PG25 CORRECTED: Major-Advisor-driven, using s2 (dept d1, Major Advisor ma1, a
    single-member committee so, after Submit, there is nothing for the Advisory Committee to
    do and the certificate goes straight to `hod_pending`) to exercise the full Unsatisfactory ->
    Satisfactory -> Submit -> HOD-revert -> MA-regenerate -> HOD-approve lifecycle end to end,
    plus MA/HOD authorization and IDOR."""
    sid = TH["s2"]
    # wrong faculty (not this student's Major Advisor) cannot act at all
    assert (await _call("POST", f"/thesis/{sid}/pg25/satisfactory", TOK["ma2"])).status_code == 404
    assert (await _call("POST", f"/thesis/{sid}/pg25/unsatisfactory", TOK["ma2"])).status_code == 404

    # attempt 1: the Major Advisor marks the seminar Unsatisfactory — a REAL state change, no
    # PG25 document, no approval workflow, submission stays blocked
    r = await _call("POST", f"/thesis/{sid}/pg25/unsatisfactory", TOK["ma1"])
    assert r.status_code == 201, r.text
    d = await _detail(sid, TOK["s2"])
    assert d["pg25"]["status"] == "unsatisfactory" and d["pg25"]["attempt_number"] == 1
    assert d["documents"]["seminar_certificate_pg25"] is None, "Unsatisfactory must never generate a PG25 document"
    # cannot Submit / regenerate against an unsatisfactory attempt
    assert (await _call("POST", f"/thesis/{sid}/pg25/submit", TOK["ma1"])).status_code == 400
    assert (await _call("POST", f"/thesis/{sid}/pg25/regenerate", TOK["ma1"])).status_code == 400

    # attempt 2 (a fresh offline seminar): the Major Advisor marks it Satisfactory
    r = await _call("POST", f"/thesis/{sid}/pg25/satisfactory", TOK["ma1"])
    assert r.status_code == 201, r.text
    cert_id = r.json()["certificate_id"]
    d = await _detail(sid, TOK["s2"])
    assert d["pg25"]["attempt_number"] == 2 and d["pg25"]["version_number"] == 1 and d["pg25"]["status"] == "generated"
    # a duplicate Satisfactory click while one is already in flight is rejected (idempotency)
    assert (await _call("POST", f"/thesis/{sid}/pg25/satisfactory", TOK["ma1"])).status_code == 409
    assert (await _call("POST", f"/thesis/{sid}/pg25/unsatisfactory", TOK["ma1"])).status_code == 409
    # not yet MA-signed -> cannot be approved by anyone yet; wrong MA cannot submit
    assert (await _call("POST", f"/thesis/{sid}/pg25/submit", TOK["ma2"])).status_code == 404

    # the real Major Advisor submits: MA signature applied, routed toward the (empty) committee
    # and straight to hod_pending since s2's committee has no OTHER accepted members
    r = await _call("POST", f"/thesis/{sid}/pg25/submit", TOK["ma1"])
    assert r.status_code == 200 and r.json()["status"] == "hod_pending", r.text
    d = await _detail(sid, TOK["s2"])
    assert d["pg25"]["ma_signed_at"] is not None and d["pg25"]["status"] == "hod_pending"
    assert d["documents"]["seminar_certificate_pg25"] is None, "still not visible to the student before HOD approval"

    # wrong-department HOD cannot approve/revert a d1 student's certificate
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/hod-approve", TOK["hod2"])).status_code == 404
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/revert", TOK["hod2"], json={"remark": "x"})).status_code == 404
    # an unrelated faculty member (not a committee signer, not the MA) is blocked everywhere
    assert (await _call("GET", f"/thesis/pg25/{cert_id}", TOK["ma2"])).status_code == 404
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/sign", TOK["ma2"])).status_code == 404
    # a revert remark is mandatory
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/revert", TOK["hod1"], json={"remark": ""})).status_code in (400, 422)

    # own-department HOD reverts (real effect this time) -> terminal for this version
    r = await _call("POST", f"/thesis/pg25/{cert_id}/revert", TOK["hod1"], json={"remark": "ZZTEST please clarify the seminar date"})
    assert r.status_code == 200 and r.json()["status"] == "reverted", r.text
    # a reverted certificate cannot be approved or re-reverted
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/hod-approve", TOK["hod1"])).status_code == 400
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/revert", TOK["hod1"], json={"remark": "again"})).status_code == 404
    # wrong MA cannot regenerate; the real MA can
    assert (await _call("POST", f"/thesis/{sid}/pg25/regenerate", TOK["ma2"])).status_code == 404
    r = await _call("POST", f"/thesis/{sid}/pg25/regenerate", TOK["ma1"])
    assert r.status_code == 201, r.text
    cert_id_v2 = r.json()["certificate_id"]
    assert cert_id_v2 != cert_id, "regeneration must create a NEW row, never resurrect the reverted one"
    d = await _detail(sid, TOK["s2"])
    assert d["pg25"]["attempt_number"] == 2 and d["pg25"]["version_number"] == 2 and d["pg25"]["status"] == "generated"
    # the OLD (reverted) certificate is preserved as history, still independently readable
    old = await _call("GET", f"/thesis/pg25/{cert_id}", TOK["ma1"])
    assert old.status_code == 200 and old.json()["status"] == "reverted" and old.json()["revert_remark"]

    # MA submits the regenerated version -> hod_pending again -> HOD (own dept) approves for real
    assert (await _call("POST", f"/thesis/{sid}/pg25/submit", TOK["ma1"])).status_code == 200
    r = await _call("POST", f"/thesis/pg25/{cert_id_v2}/hod-approve", TOK["hod1"])
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    d = await _detail(sid, TOK["s2"])
    assert d["pg25"]["status"] == "approved" and d["documents"]["seminar_certificate_pg25"] is not None
    doc_id = d["documents"]["seminar_certificate_pg25"]["id"]
    assert (await _call("GET", f"/thesis/{sid}/documents/{doc_id}/download", TOK["s2"])).status_code == 200
    # re-approving / re-reverting an already-approved certificate is refused
    assert (await _call("POST", f"/thesis/pg25/{cert_id_v2}/hod-approve", TOK["hod1"])).status_code == 400
    assert (await _call("POST", f"/thesis/pg25/{cert_id_v2}/revert", TOK["hod1"], json={"remark": "x"})).status_code == 404
    # a fresh attempt can no longer be started once approved
    assert (await _call("POST", f"/thesis/{sid}/pg25/satisfactory", TOK["ma1"])).status_code == 409

    # HOD's inbox no longer lists s2 (nothing left pending their approval)
    hod_rows = (await _call("GET", "/thesis/pg25/hod", TOK["hod1"])).json()
    assert not any(r["thesis_id"] == sid for r in hod_rows)
    # student isolation: another student cannot see/act on s2's certificate by id
    assert (await _call("GET", f"/thesis/pg25/{cert_id_v2}", TOK["s1"])).status_code in (401, 403, 404)
    assert (await _call("POST", f"/thesis/pg25/{cert_id_v2}/sign", TOK["s2"])).status_code in (401, 403, 404)


async def t_pg25_committee_multi_signer_and_department_isolation():
    """PG25 CORRECTED, multi-signer committee (s_lock: Major Advisor ma_lock + committee member
    mem_lock) — exercises real committee sign/IDOR/status-transition/Home-Pending behavior that
    a solo-Major-Advisor committee (s2, above) cannot. s_lock's Thesis is created here (needed
    before `t_major_advisor_committee_lock` runs later and reuses it); `_complete_pg25` is
    idempotent, so that later test's own call simply confirms the already-approved state."""
    await _create_thesis("s_lock")
    sid = TH["s_lock"]
    r = await _call("POST", f"/thesis/{sid}/pg25/satisfactory", TOK["ma_lock"])
    assert r.status_code == 201, r.text
    cert_id = r.json()["certificate_id"]
    assert (await _call("POST", f"/thesis/{sid}/pg25/submit", TOK["ma_lock"])).status_code == 200
    d = await _detail(sid, TOK["s_lock"])
    assert d["pg25"]["status"] == "committee_pending" and d["pg25"]["signatures_required"] == 1

    # an unrelated faculty member cannot sign, view, or revert
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/sign", TOK["ma2"])).status_code == 404
    assert (await _call("GET", f"/thesis/pg25/{cert_id}", TOK["ma2"])).status_code == 404
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/revert", TOK["ma2"], json={"remark": "x"})).status_code == 404
    # the Major Advisor (already signed via Submit) has no separate committee signature row
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/sign", TOK["ma_lock"])).status_code == 404
    # appears in mem_lock's Pending, not yet in Home
    pending = (await _call("GET", "/thesis/pg25/mine/pending", TOK["mem_lock"])).json()
    assert any(r["certificate_id"] == cert_id for r in pending)
    home = (await _call("GET", "/thesis/pg25/mine/home", TOK["mem_lock"])).json()
    assert not any(r["certificate_id"] == cert_id for r in home)

    # the real committee member signs -> status moves to hod_pending (only one required signer)
    r = await _call("POST", f"/thesis/pg25/{cert_id}/sign", TOK["mem_lock"])
    assert r.status_code == 200 and r.json()["status"] == "hod_pending", r.text
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/sign", TOK["mem_lock"])).status_code == 400, "already approved"
    # wrong-department HOD blocked; own-department HOD approves
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/hod-approve", TOK["hod2"])).status_code == 404
    assert (await _call("POST", f"/thesis/pg25/{cert_id}/hod-approve", TOK["hod1"])).status_code == 200
    home = (await _call("GET", "/thesis/pg25/mine/home", TOK["mem_lock"])).json()
    assert any(r["certificate_id"] == cert_id for r in home)


async def t_certificate_i_authorization_and_regeneration():
    """Section 19/20/21/25/29: only the real Major Advisor may generate; wrong stage/wrong
    person rejected; approval blocked until generated; and — using s_revert's already-exercised
    revert/resubmit history from `t_revert_matrix` — an OBSOLETE Certificate I from an earlier,
    reverted cycle does NOT satisfy the newest cycle's requirement."""
    # s2: PG25 was already approved by t_pg25_ma_driven_lifecycle_and_idor; complete the
    # remaining submission preconditions and submit to reach major_advisor_pending.
    sid = TH["s2"]
    await _make_submittable("s2")
    await _submit("s2")
    assert (await _row(sid)).status == "major_advisor_pending"
    # wrong person (not this student's Major Advisor) cannot generate
    assert (await _call("POST", f"/thesis/{sid}/certificate-i/generate", TOK["ma2"])).status_code == 403
    # approval is blocked before Certificate I exists for this cycle
    r = await _approve(sid, TOK["ma1"], expect=400)
    assert "Certificate I" in r.json()["detail"], r.text
    # the real Major Advisor generates -> a real PDF, auto-signed, with dynamic (not hard-coded) data
    r = await _call("POST", f"/thesis/{sid}/certificate-i/generate", TOK["ma1"])
    assert r.status_code == 201, r.text
    doc_id = r.json()["document_id"]
    dl = await _call("GET", f"/thesis/{sid}/documents/{doc_id}/download", TOK["s2"])
    assert dl.status_code == 200 and dl.headers["content-type"] == "application/pdf"
    body_text = _extract_pdf_text(dl.content)
    assert "assam agricultural university" not in body_text.lower()
    assert "assam veterinary" in body_text.lower()
    # generating again for the SAME (still-active) cycle is rejected (no duplicate versions
    # without cause)
    assert (await _call("POST", f"/thesis/{sid}/certificate-i/generate", TOK["ma1"])).status_code == 409
    # now approval succeeds
    await _approve(sid, TOK["ma1"])
    assert (await _row(sid)).status == "hod_pending"

    # Regeneration-after-revert regression (Section 21), using s_revert's real history: every
    # `before=["ma1"]` iteration of `t_revert_matrix` called `_generate_cert_i("s_revert", ...)`
    # again on a freshly-active cycle after the previous one was reverted. If an obsolete
    # Certificate I had incorrectly satisfied the new cycle, that call would have hit the
    # generate endpoint's OWN "already generated" 409 rather than succeeding — which it did not
    # (that test already passed) — and independently: there must be MORE than one
    # certificate_i_pg27 version on s_revert's thesis, each tied to a DIFFERENT cycle_id.
    sid_r = TH["s_revert"]
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            select(ThesisDocument.version_number, ThesisDocument.cycle_id)
            .where(ThesisDocument.thesis_id == uuid.UUID(sid_r), ThesisDocument.document_type == "certificate_i_pg27")
            .order_by(ThesisDocument.version_number)
        )).all()
    assert len(rows) >= 2, "s_revert's revert/resubmit history must have produced more than one Certificate I version"
    cycle_ids = {r[1] for r in rows}
    assert len(cycle_ids) == len(rows), "each Certificate I version must be tied to its OWN (different) approval cycle, never reused"


# ── FINAL THESIS (this revision) ────────────────────────────────────────────────────────────

async def t_final_thesis_classification():
    """Section 2/40/41 of the confirmed rules: first creation -> initial; a client-supplied
    `thesis_type` is rejected outright (schema `extra=forbid`); a second attempt while Initial
    is still incomplete -> rejected; second creation once Initial is `approved` -> a genuinely
    SEPARATE `final` row; a third attempt is always rejected."""
    r = await _call("POST", "/thesis", TOK["s_final"], json={"thesis_type": "final"})
    assert r.status_code == 422, r.text

    r = await _create_thesis("s_final")
    assert r.json()["thesis_type"] == "initial", r.text
    assert (await _call("POST", "/thesis", TOK["s_final"], json={})).status_code == 409

    await _complete_initial_thesis("s_final")  # skips the create step (already in TH)

    # The student cannot start the Final Thesis; before "Send for Viva Voce" nobody below the Incharge sees the examiners' work
    assert (await _call("POST", "/thesis", TOK["s_final"], json={})).status_code == 409
    sid = TH["s_final"]
    ev = (await _evaluations(sid))[0]
    docs = f"/thesis/{sid}/evaluations/{ev.id}/documents"
    for who in ("s_final", "ma1", "hod1"):
        assert "external_report" not in await _detail(sid, TOK[who]), who
        assert (await _call("GET", f"{docs}/report", TOK[who])).status_code == 404, who
    assert (await _detail(sid, TOK["incharge"]))["can_send_viva"] is True
    inbox = (await _call("GET", "/thesis/pending-approvals", TOK["incharge"])).json()
    assert any(x["thesis_id"] == sid and x["acting_as"] == "Send for Viva Voce" for x in inbox), inbox
    assert (await _call("POST", f"/thesis/{sid}/send-for-viva", TOK["hod1"])).status_code == 403

    await _create_final_thesis("s_final", unlock=False)
    fid = FINAL_TH["s_final"]
    assert (await _call("POST", f"/thesis/{sid}/send-for-viva", TOK["incharge"])).status_code == 409
    locked = await _detail(fid, TOK["s_final"])
    assert locked["status"] == "viva_pending" and locked["can_edit"] is False
    assert (await _call("PATCH", f"/thesis/{fid}", TOK["s_final"], json={"abstract": "x"})).status_code == 400
    assert (await _call("POST", f"/thesis/{fid}/pg25a/generate", TOK["s_final"])).status_code == 400
    for who in ("s_final", "ma1", "hod1"):
        row = (await _detail(sid, TOK[who]))["external_report"][0]
        assert "designation" in row and not {"marks", "has_bill"} & row.keys(), (who, row)
        assert (await _call("GET", f"{docs}/report", TOK[who])).status_code == 200, who
        for kind in ("gradesheet", "bill"):
            assert (await _call("GET", f"{docs}/{kind}", TOK[who])).status_code == 404, (who, kind)
        assert (await _call("GET", f"/thesis/{sid}/final-gradesheet", TOK[who])).status_code == 404, who
    await _set_status(fid, "draft")
    initial_detail = await _detail(TH["s_final"], TOK["s_final"])
    final_detail = await _detail(FINAL_TH["s_final"], TOK["s_final"])
    assert final_detail["thesis_type"] == "final" and final_detail["status"] == "draft"
    assert final_detail["id"] != initial_detail["id"], "Final Thesis must be a SEPARATE row, never the same id"
    assert final_detail["title"] == initial_detail["title"], "Final Thesis title should default to the Initial Thesis's own title"
    # Initial Thesis's own documents/plagiarism data must not leak into the new Final row
    assert final_detail["documents"]["thesis_file"] is None
    assert final_detail["plagiarism_student_percent"] is None
    assert "seminar_certificate_pg25" not in final_detail["documents"], "Initial-only document types must not appear in Final Thesis's document set"
    assert "certificate_i_pg27" not in final_detail["documents"]
    assert set(final_detail["documents"].keys()) == {"thesis_file", "plagiarism_student_report", "plagiarism_library_report", "plagiarism_library_avfu_report", "pg05a", "pg05b", "pg25a_certificate", "viva_voce_certificate"}

    # a third creation attempt is always rejected
    assert (await _call("POST", "/thesis", TOK["s_final"], json={})).status_code == 409
    # cross-student: s2 cannot see s_final's Final Thesis by id
    assert (await _call("GET", f"/thesis/{FINAL_TH['s_final']}", TOK["s2"])).status_code == 404


async def t_final_thesis_second_creation_blocked_before_approval():
    """A dedicated student whose Initial Thesis is submitted but NOT yet approved — the second
    `POST /thesis` must be rejected at every intermediate state, not merely while still a draft."""
    await _create_thesis("s_final2")
    await _make_submittable("s_final2")
    await _complete_pg25("s_final2")
    await _submit("s_final2")
    assert (await _row(TH["s_final2"])).status == "committee_pending"
    r = await _call("POST", "/thesis", TOK["s_final2"], json={})
    assert r.status_code == 409 and "approved" in r.json()["detail"].lower(), r.text


async def t_pg05_documents():
    """Section 5: PG-05(A)/(B) are simple student-uploaded PDFs, own Final Thesis only, no
    approval workflow, PDF-only validation reusing the existing PDF infrastructure."""
    fid = FINAL_TH["s_final"]
    tok = TOK["s_final"]
    good_pdf = _pdf()
    for doc_type in ("pg05a", "pg05b"):
        assert (await _upload_doc(fid, doc_type, tok, data=good_pdf, filename="x.docx", ct="application/vnd.openxmlformats-officedocument.wordprocessingml.document")).status_code == 400
        assert (await _upload_doc(fid, doc_type, tok, data=b"not a pdf", filename="x.pdf", ct="application/pdf")).status_code == 400
        r = await _upload_doc(fid, doc_type, tok, data=good_pdf, filename="x.pdf", ct="application/pdf")
        assert r.status_code == 201, (doc_type, r.text)
    # cannot upload PG-05(A)/(B) to the INITIAL thesis row (wrong document set for that type)
    assert (await _upload_doc(TH["s_final"], "pg05a", tok, data=good_pdf, filename="x.pdf", ct="application/pdf")).status_code == 404
    # another student cannot upload/read
    assert (await _upload_doc(fid, "pg05a", TOK["s2"], data=good_pdf, filename="x.pdf", ct="application/pdf")).status_code == 404
    doc_id = (await _detail(fid, tok))["documents"]["pg05a"]["id"]
    assert (await _call("GET", f"/thesis/{fid}/documents/{doc_id}/download", TOK["s2"])).status_code == 404
    assert (await _call("GET", f"/thesis/{fid}/documents/{doc_id}/download", tok)).status_code == 200


async def t_pg25a_lifecycle_and_idor():
    """Section 6-11: student generates+auto-signs PG-25(A), submits to the real Major Advisor,
    who approves -> real Advisory Committee (s_final has none besides the MA, so this skips
    straight to HOD) -> HOD -> Incharge -> DPGS -> approved. Also: IDOR, revert-then-regenerate,
    stale-version rejection, and that Incharge never appears as a named signatory on the PDF."""
    fid = FINAL_TH["s_final"]
    tok = TOK["s_final"]

    # cannot submit/regenerate before generating
    assert (await _call("POST", f"/thesis/{fid}/pg25a/submit", tok)).status_code == 400
    assert (await _call("POST", f"/thesis/{fid}/pg25a/regenerate", tok)).status_code == 400
    # another student cannot generate for s_final's Final Thesis
    assert (await _call("POST", f"/thesis/{fid}/pg25a/generate", TOK["s2"])).status_code == 404

    r = await _call("POST", f"/thesis/{fid}/pg25a/generate", tok)
    assert r.status_code == 201, r.text
    cert_id = r.json()["certificate_id"]
    d = await _detail(fid, tok)
    assert d["pg25a"]["status"] == "generated" and d["pg25a"]["student_signed_at"] is not None
    assert d["documents"]["pg25a_certificate"] is None, "not yet approved -> not a visible Student Document"
    # duplicate generate rejected
    assert (await _call("POST", f"/thesis/{fid}/pg25a/generate", tok)).status_code == 409

    assert (await _call("POST", f"/thesis/{fid}/pg25a/submit", tok)).status_code == 200
    d = await _detail(fid, tok)
    assert d["pg25a"]["status"] == "ma_pending"

    # unrelated faculty cannot approve as MA; the real MA can
    assert (await _call("POST", f"/thesis/finalcert/{cert_id}/ma-approve", TOK["ma2"])).status_code == 404
    r = await _call("POST", f"/thesis/finalcert/{cert_id}/ma-approve", TOK["ma1"])
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "hod_pending", "s_final's committee has no OTHER accepted members -> straight to HOD"

    # wrong-department HOD blocked; Incharge/DPGS cannot act out of order
    assert (await _call("POST", f"/thesis/finalcert/{cert_id}/hod-approve", TOK["hod2"])).status_code == 404
    assert (await _call("POST", f"/thesis/finalcert/{cert_id}/incharge-approve", TOK["incharge"])).status_code == 400
    assert (await _call("POST", f"/thesis/finalcert/{cert_id}/dpgs-approve", TOK["dpgs"])).status_code == 400

    # HOD reverts (real effect) -> student must regenerate
    r = await _call("POST", f"/thesis/finalcert/{cert_id}/revert", TOK["hod1"], json={"remark": "ZZTEST fix the discipline line"})
    assert r.status_code == 200 and r.json()["status"] == "reverted", r.text
    assert (await _call("POST", f"/thesis/finalcert/{cert_id}/hod-approve", TOK["hod1"])).status_code == 400
    # a stale (reverted) certificate cannot be approved by anyone, at any stage
    assert (await _call("POST", f"/thesis/finalcert/{cert_id}/ma-approve", TOK["ma1"])).status_code == 400

    # wrong student cannot regenerate; the real student can
    assert (await _call("POST", f"/thesis/{fid}/pg25a/regenerate", TOK["s2"])).status_code == 404
    r = await _call("POST", f"/thesis/{fid}/pg25a/regenerate", tok)
    assert r.status_code == 201, r.text
    cert_id_v2 = r.json()["certificate_id"]
    assert cert_id_v2 != cert_id
    d = await _detail(fid, tok)
    assert d["pg25a"]["version_number"] == 2 and d["pg25a"]["attempt_number"] == 1
    old = await _call("GET", f"/thesis/finalcert/{cert_id}", tok)
    assert old.status_code == 200 and old.json()["status"] == "reverted", "old version preserved as history"

    await _call("POST", f"/thesis/{fid}/pg25a/submit", tok)
    await _call("POST", f"/thesis/finalcert/{cert_id_v2}/ma-approve", TOK["ma1"])
    assert (await _call("POST", f"/thesis/finalcert/{cert_id_v2}/hod-approve", TOK["hod2"])).status_code == 404
    assert (await _call("POST", f"/thesis/finalcert/{cert_id_v2}/hod-approve", TOK["hod1"])).status_code == 200
    d = await _detail(fid, tok)
    assert d["pg25a"]["status"] == "incharge_pending"
    # Incharge/DPGS: bare role check, no department scoping (single-holder roles)
    assert (await _call("POST", f"/thesis/finalcert/{cert_id_v2}/incharge-approve", TOK["ma1"])).status_code == 403
    r = await _call("POST", f"/thesis/finalcert/{cert_id_v2}/incharge-approve", TOK["incharge"])
    assert r.status_code == 200 and r.json()["status"] == "dpgs_pending", r.text
    r = await _call("POST", f"/thesis/finalcert/{cert_id_v2}/dpgs-approve", TOK["dpgs"])
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text

    d = await _detail(fid, tok)
    assert d["pg25a"]["status"] == "approved" and d["documents"]["pg25a_certificate"] is not None
    doc_id = d["documents"]["pg25a_certificate"]["id"]
    dl = await _call("GET", f"/thesis/{fid}/documents/{doc_id}/download", tok)
    assert dl.status_code == 200 and dl.headers["content-type"] == "application/pdf"
    body_text = _extract_pdf_text(dl.content)
    assert "assam agricultural university" not in body_text.lower()
    assert "assam veterinary" in body_text.lower()
    assert "incharge" not in body_text.lower(), "Incharge Academic Cell must NEVER be a named signatory on PG-25(A)"

    # once approved, no new attempt/regeneration is possible
    assert (await _call("POST", f"/thesis/{fid}/pg25a/generate", tok)).status_code == 409
    assert (await _call("POST", f"/thesis/{fid}/pg25a/regenerate", tok)).status_code == 400


async def t_pg25a_committee_multi_signer():
    """s_final2's committee has TWO accepted members besides needing the MA step (ma_lock +
    mem_lock) — exercises the real committee-approval phase that s_final's solo committee
    cannot (mirrors the Initial-Thesis PG25 multi-signer test)."""
    await _complete_initial_thesis("s_final2")
    await _create_final_thesis("s_final2")
    fid = FINAL_TH["s_final2"]
    tok = TOK["s_final2"]

    r = await _call("POST", f"/thesis/{fid}/pg25a/generate", tok)
    assert r.status_code == 201, r.text
    cert_id = r.json()["certificate_id"]
    await _call("POST", f"/thesis/{fid}/pg25a/submit", tok)
    r = await _call("POST", f"/thesis/finalcert/{cert_id}/ma-approve", TOK["ma_lock"])
    assert r.status_code == 200 and r.json()["status"] == "committee_pending", r.text

    # unrelated faculty cannot sign; the real committee member can
    assert (await _call("POST", f"/thesis/finalcert/{cert_id}/sign", TOK["ma2"])).status_code == 404
    pending = (await _call("GET", "/thesis/finalcert/mine/pending?kind=pg25a", TOK["mem_lock"])).json()
    assert any(r["certificate_id"] == cert_id for r in pending)
    r = await _call("POST", f"/thesis/finalcert/{cert_id}/sign", TOK["mem_lock"])
    assert r.status_code == 200 and r.json()["status"] == "hod_pending", r.text
    assert (await _call("POST", f"/thesis/finalcert/{cert_id}/sign", TOK["mem_lock"])).status_code == 400

    await _call("POST", f"/thesis/finalcert/{cert_id}/hod-approve", TOK["hod1"])
    await _call("POST", f"/thesis/finalcert/{cert_id}/incharge-approve", TOK["incharge"])
    r = await _call("POST", f"/thesis/finalcert/{cert_id}/dpgs-approve", TOK["dpgs"])
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    home = (await _call("GET", "/thesis/finalcert/mine/home?kind=pg25a", TOK["mem_lock"])).json()
    assert any(r["certificate_id"] == cert_id for r in home)


async def t_viva_lifecycle_and_idor():
    """Section 13-19: MA-driven generation (Satisfactory), Unsatisfactory as a real terminal
    action supporting repeated attempts, Submit/sign, committee/HOD/Incharge/DPGS approval,
    revert/regenerate, Faculty Pending view, and IDOR — independent of PG-25(A) (s_final's own
    PG-25(A) may already be approved by an earlier test; Viva has no dependency on it)."""
    fid = FINAL_TH["s_final"]
    tok = TOK["s_final"]

    await _set_status(fid, "viva_pending")    # the real state until the Viva is approved
    # MA's advisee list includes s_final's Final Thesis
    ma_rows = (await _call("GET", "/thesis/viva/ma", TOK["ma1"])).json()
    row = next(r for r in ma_rows if r["thesis_id"] == fid)
    assert row["can_satisfactory"] and row["can_unsatisfactory"]

    # wrong MA cannot act
    assert (await _call("POST", f"/thesis/{fid}/viva/satisfactory", TOK["ma2"])).status_code == 404
    assert (await _call("POST", f"/thesis/{fid}/viva/unsatisfactory", TOK["ma2"])).status_code == 404

    # attempt 1: Unsatisfactory -> terminal, no certificate, no chain
    r = await _call("POST", f"/thesis/{fid}/viva/unsatisfactory", TOK["ma1"])
    assert r.status_code == 201, r.text
    d = await _detail(fid, tok)
    assert d["viva"]["status"] == "unsatisfactory" and d["viva"]["attempt_number"] == 1
    assert d["documents"]["viva_voce_certificate"] is None
    assert (await _call("POST", f"/thesis/{fid}/viva/submit", TOK["ma1"])).status_code == 400

    # attempt 2: Satisfactory succeeds — attempt 1 was terminal, so a fresh attempt is allowed
    r = await _call("POST", f"/thesis/{fid}/viva/satisfactory", TOK["ma1"])
    assert r.status_code == 201, r.text
    cert_id = r.json()["certificate_id"]
    d = await _detail(fid, tok)
    assert d["viva"]["attempt_number"] == 2 and d["viva"]["status"] == "generated"
    # duplicate Satisfactory/Unsatisfactory rejected while one is already in flight
    assert (await _call("POST", f"/thesis/{fid}/viva/satisfactory", TOK["ma1"])).status_code == 409
    assert (await _call("POST", f"/thesis/{fid}/viva/unsatisfactory", TOK["ma1"])).status_code == 409

    # MA submits -> straight to hod_pending (s_final's committee has no other accepted members)
    r = await _call("POST", f"/thesis/{fid}/viva/submit", TOK["ma1"])
    assert r.status_code == 200 and r.json()["status"] == "hod_pending", r.text

    # HOD reverts (real effect) -> MA must regenerate
    r = await _call("POST", f"/thesis/finalcert/{cert_id}/revert", TOK["hod1"], json={"remark": "ZZTEST redo the viva date"})
    assert r.status_code == 200 and r.json()["status"] == "reverted", r.text
    assert (await _call("POST", f"/thesis/{fid}/viva/regenerate", TOK["ma2"])).status_code == 404
    r = await _call("POST", f"/thesis/{fid}/viva/regenerate", TOK["ma1"])
    assert r.status_code == 201, r.text
    cert_id_v2 = r.json()["certificate_id"]
    assert cert_id_v2 != cert_id
    d = await _detail(fid, tok)
    assert d["viva"]["attempt_number"] == 2 and d["viva"]["version_number"] == 2
    old = await _call("GET", f"/thesis/finalcert/{cert_id}", TOK["ma1"])
    assert old.status_code == 200 and old.json()["status"] == "reverted"

    await _call("POST", f"/thesis/{fid}/viva/submit", TOK["ma1"])
    assert (await _call("POST", f"/thesis/finalcert/{cert_id_v2}/hod-approve", TOK["hod2"])).status_code == 404
    assert (await _call("POST", f"/thesis/finalcert/{cert_id_v2}/hod-approve", TOK["hod1"])).status_code == 200
    assert (await _call("POST", f"/thesis/finalcert/{cert_id_v2}/incharge-approve", TOK["incharge"])).status_code == 200
    r = await _call("POST", f"/thesis/finalcert/{cert_id_v2}/dpgs-approve", TOK["dpgs"])
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text

    d = await _detail(fid, tok)
    assert d["status"] == "draft" and d["can_edit"] is True, "DPGS approval of the Viva opens the Final Thesis"
    assert d["viva"]["status"] == "approved" and d["documents"]["viva_voce_certificate"] is not None
    doc_id = d["documents"]["viva_voce_certificate"]["id"]
    dl = await _call("GET", f"/thesis/{fid}/documents/{doc_id}/download", tok)
    assert dl.status_code == 200 and dl.headers["content-type"] == "application/pdf"
    body_text = _extract_pdf_text(dl.content)
    assert "assam agricultural university" not in body_text.lower()
    assert "assam veterinary" in body_text.lower()
    assert "incharge" not in body_text.lower(), "Incharge Academic Cell must NEVER be a named signatory on the Viva certificate"
    # student isolation
    assert (await _call("GET", f"/thesis/finalcert/{cert_id_v2}", TOK["s2"])).status_code == 404
    assert (await _call("POST", f"/thesis/finalcert/{cert_id_v2}/sign", TOK["s2"])).status_code in (403, 404)


async def t_viva_committee_pending_view_and_multi_signer():
    """Section 18: Faculty Pending view scoped to REAL committee membership only, using
    s_final2's multi-member committee (ma_lock + mem_lock)."""
    fid = FINAL_TH["s_final2"]
    r = await _call("POST", f"/thesis/{fid}/viva/satisfactory", TOK["ma_lock"])
    assert r.status_code == 201, r.text
    cert_id = r.json()["certificate_id"]
    r = await _call("POST", f"/thesis/{fid}/viva/submit", TOK["ma_lock"])
    assert r.status_code == 200 and r.json()["status"] == "committee_pending", r.text

    # unrelated faculty does not see/approve
    unrelated_pending = (await _call("GET", "/thesis/finalcert/mine/pending?kind=viva", TOK["ma2"])).json()
    assert not any(r["certificate_id"] == cert_id for r in unrelated_pending)
    assert (await _call("POST", f"/thesis/finalcert/{cert_id}/sign", TOK["ma2"])).status_code == 404

    pending = (await _call("GET", "/thesis/finalcert/mine/pending?kind=viva", TOK["mem_lock"])).json()
    row = next(r for r in pending if r["certificate_id"] == cert_id)
    assert row["status"] == "committee_pending" and row["student_roll"]
    r = await _call("POST", f"/thesis/finalcert/{cert_id}/sign", TOK["mem_lock"])
    assert r.status_code == 200 and r.json()["status"] == "hod_pending", r.text

    await _call("POST", f"/thesis/finalcert/{cert_id}/hod-approve", TOK["hod1"])
    await _call("POST", f"/thesis/finalcert/{cert_id}/incharge-approve", TOK["incharge"])
    r = await _call("POST", f"/thesis/finalcert/{cert_id}/dpgs-approve", TOK["dpgs"])
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    home = (await _call("GET", "/thesis/finalcert/mine/home?kind=viva", TOK["mem_lock"])).json()
    assert any(r["certificate_id"] == cert_id for r in home)


async def t_viva_ma_academic_year_semester_filter():
    """Audit correction: an earlier pass claimed no per-student Semester field exists anywhere
    in AMS. `CourseRegistration(student_id, semester_id, calendar_id)` is a real, authoritative,
    unique-per-(student, semester) record — the same source Progress Report itself already
    relies on. Verifies the filter genuinely discriminates using two REAL, pre-existing
    Semester rows (never fabricated academic structure) and a single temporary registration row
    against a zztest student, cleaned up in `_teardown`."""
    async with AsyncSessionLocal() as db:
        from app.models.academic import Semester
        semesters = (await db.execute(select(Semester.id, Semester.calendar_id).limit(2))).all()
        if len(semesters) < 2:
            record("VIVA SEMESTER FILTER: skipped — fewer than 2 real Semester rows exist in this environment", True)
            return
        (sem_a, cal_a), (sem_b, _) = semesters
        db.add(CourseRegistration(student_id=U["s_final"], semester_id=sem_a, calendar_id=cal_a, stage="teacher_pending"))
        await db.commit()

    # no filter -> s_final still appears (backward compatible)
    rows = (await _call("GET", "/thesis/viva/ma", TOK["ma1"])).json()
    assert any(r["thesis_id"] == FINAL_TH["s_final"] for r in rows)

    # matching Academic Year + Semester -> included
    rows = (await _call("GET", f"/thesis/viva/ma?academic_year_id={cal_a}&semester_id={sem_a}", TOK["ma1"])).json()
    assert any(r["thesis_id"] == FINAL_TH["s_final"] for r in rows), "student IS registered in this semester — must appear"

    # a DIFFERENT real semester -> excluded (the student has no registration there)
    rows = (await _call("GET", f"/thesis/viva/ma?semester_id={sem_b}", TOK["ma1"])).json()
    assert not any(r["thesis_id"] == FINAL_TH["s_final"] for r in rows), "student is NOT registered in this semester — must be excluded"

    # a client-supplied academic_year_id/semester_id that isn't even a real UUID relationship
    # for this student cannot be used to fabricate inclusion — a random, unrelated real semester
    # id (sem_b) already proved exclusion above; a syntactically-invalid id is simply rejected
    r = await _call("GET", "/thesis/viva/ma?semester_id=not-a-uuid", TOK["ma1"])
    assert r.status_code == 422, r.text


async def t_final_thesis_submission_gate_and_main_chain():
    """Section 20/21/46: every Final Thesis prerequisite rejected one at a time, then a
    complete submission proceeds through MA -> HOD -> Librarian -> Incharge -> DPGS with NO
    External Examiner and NO Certificate I, reaching `approved`."""
    fid = FINAL_TH["s_final"]
    tok = TOK["s_final"]
    # at this point (after t_pg25a_lifecycle_and_idor + t_viva_lifecycle_and_idor) PG-25(A) and
    # Viva are both already approved for s_final's Final Thesis; PG-05(A)/(B) were uploaded in
    # t_pg05_documents. Only the shared thesis_file/plagiarism/abstract fields remain.
    r = await _submit_final(fid, tok, expect=400)
    assert "Thesis File (PDF)" in r.json()["detail"], r.text
    assert (await _upload_doc(fid, "thesis_file", tok)).status_code == 400, "Final Thesis file is PDF only (0066)"
    assert (await _upload_pdf(fid, "thesis_file", tok)).status_code == 201
    r = await _submit_final(fid, tok, expect=400)
    assert "plagiarism percentage" in r.json()["detail"], r.text
    await _call("PATCH", f"/thesis/{fid}", tok, json={"plagiarism_student_percent": 4.0, "plagiarism_software_name": "ZZTEST Turnitin"})
    r = await _submit_final(fid, tok, expect=400)
    assert "Abstract" in r.json()["detail"], r.text   # Final Thesis keeps the abstract
    await _call("PATCH", f"/thesis/{fid}", tok, json={"abstract": "ZZTEST final abstract."})

    r = await _submit_final(fid, tok, expect=200)
    assert r.json()["status"] == "major_advisor_pending"
    cyc = (await _cycles(fid))[-1]
    stages = await _stages(cyc.id)
    assert [s.stage_type for s in stages] == ["major_advisor", "hod", "librarian", "incharge_academic_cell", "dpgs"], "Final Thesis chain must have NO dpgs_final / External Examiner stage"

    # Certificate I is NOT required for Final Thesis's Major Advisor stage
    await _approve(fid, TOK["ma1"])
    assert (await _row(fid)).status == "hod_pending"
    await _approve(fid, TOK["hod1"])
    assert (await _row(fid)).status == "librarian_pending"
    # Librarian cannot complete without the plagiarism report/percentage, exactly like Initial
    r = await _approve(fid, TOK["librarian1"], expect=400)
    assert "plagiarism" in r.json()["detail"].lower(), r.text
    await _set_library_data(fid, TOK["librarian1"])
    await _approve(fid, TOK["librarian1"])
    assert (await _row(fid)).status == "incharge_pending"
    await _approve(fid, TOK["incharge"])
    assert (await _row(fid)).status == "dpgs_pending"
    r = await _approve(fid, TOK["dpgs"])
    assert (await _row(fid)).status == "approved", "DPGS is the LAST stage for Final Thesis — no External Examiner, no dpgs_final"

    # no Certificate I document was ever created for this Final Thesis
    d = await _detail(fid, tok)
    assert "certificate_i_pg27" not in d["documents"]


async def t_oversight_list_super_admin_and_vc():
    """0066: Super Admin / Vice Chancellor get a read-only list of every submitted Initial + Final Thesis
    (filterable by thesis_type in the UI); drafts excluded; other roles refused; VC may open a submitted one."""
    await _mk_user("vc", UserRole.VICE_CHANCELLOR, None)
    TOK["vc"] = await _session(U["vc"])
    for tok in (S["SA"], TOK["vc"]):
        r = await _call("GET", "/thesis/all", tok)
        assert r.status_code == 200, r.text
        rows = {row["thesis_id"]: row for row in r.json()}
        assert rows[TH["s1"]]["thesis_type"] == "initial" and rows[FINAL_TH["s_final"]]["thesis_type"] == "final"
        assert all(row["status"] != "draft" for row in rows.values())
    assert (await _call("GET", "/thesis/all", TOK["s1"])).status_code == 403, "a student has no list"
    for key in ("dpgs", "hod1", "ma1", "librarian1"):     # approvers get the same list, narrowed to the theses they may view
        assert (await _call("GET", "/thesis/all", TOK[key])).status_code == 200, key
    assert (await _detail(TH["s1"], TOK["vc"]))["my_pending_stage"] is None
    assert (await _call("POST", f"/thesis/{TH['s1']}/approval/approve", TOK["vc"], json={})).status_code == 403, "read-only"


async def t_student_withdrawal():
    """Withdrawal freezes the student's records everywhere (here: a Thesis waiting at the Incharge) without changing them; Restore undoes it."""
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.core.dependencies import get_sap_user_ready
    sid, student, base = TH["s_lib2"], U["s_lib2"], f"/students/{U['s_lib2']}"
    assert (await _row(sid)).status == "incharge_pending"
    inbox = lambda: _call("GET", "/thesis/pending-approvals", TOK["incharge"])
    assert any(x["thesis_id"] == sid for x in (await inbox()).json())

    assert (await _call("POST", f"{base}/withdraw", TOK["ma1"], json={"reason": "x"})).status_code == 403, "only HOD / Incharge"
    assert (await _call("POST", f"{base}/withdraw", TOK["hod2"], json={"reason": "x"})).status_code == 404, "another department"
    assert (await _call("POST", f"{base}/withdraw", TOK["incharge"], json={"reason": " "})).status_code == 400
    assert (await _call("GET", f"{base}/overview", TOK["ma1"])).status_code == 200, "faculty see their advisee"
    r = await _call("POST", f"{base}/withdraw", TOK["incharge"], json={"reason": "ZZTEST left the programme"})
    assert r.status_code == 200, r.text
    assert (await _call("POST", f"{base}/withdraw", TOK["hod1"], json={"reason": "again"})).status_code == 409

    assert not any(x["thesis_id"] == sid for x in (await inbox()).json())
    r = await _call("POST", f"/thesis/{sid}/approval/approve", TOK["incharge"], json={})
    assert r.status_code == 409 and "withdrawn" in r.json()["detail"], r.text
    assert (await _call("POST", f"/thesis/{sid}/approval/revert", TOK["incharge"], json={"remark": "no"})).status_code == 409
    assert (await _row(sid)).status == "incharge_pending", "frozen, not changed"
    r = await _call("GET", f"/thesis/{sid}", TOK["s_lib2"])
    assert r.status_code == 403 and "withdrawn" in r.json()["detail"], r.text

    listed = lambda extra: _call("GET", f"/students?page_size=100&q=ZZTEST{extra}", TOK["incharge"])
    assert str(student) not in [x["id"] for x in (await listed("")).json()["items"]]
    assert str(student) in [x["id"] for x in (await listed("&withdrawn=true")).json()["items"]]
    o = (await _call("GET", f"{base}/overview", TOK["incharge"])).json()
    assert o["committee"]["status_label"] == "Released" and o["can_withdraw"] and o["withdrawal_reason"]
    assert any(h["module"] == "Initial Thesis" and h["state"] == "Student withdrawn" and h["events"] for h in o["history"]), o["history"]
    assert (await _call("GET", f"/requests/thesis/{sid}", TOK["incharge"])).json()["state_label"] == "Student withdrawn"
    assert (await _call("GET", f"{base}/overview", TOK["ma1"])).status_code == 404, "the released advisor loses access"

    # SAP: reading stays, writing is refused
    gone = SimpleNamespace(must_change_password=False, withdrawn_at=datetime.now(timezone.utc))
    assert await get_sap_user_ready(SimpleNamespace(method="GET"), gone) is gone
    try:
        await get_sap_user_ready(SimpleNamespace(method="POST"), gone)
        raise AssertionError("a withdrawn student could write in SAP")
    except HTTPException as exc:
        assert exc.status_code == 403

    assert (await _call("POST", f"{base}/restore", TOK["hod1"], json={})).status_code == 200, "restore reason is optional"
    assert any(x["thesis_id"] == sid for x in (await inbox()).json())
    await _approve(sid, TOK["incharge"])
    assert (await _row(sid)).status == "dpgs_pending"


async def _submit_final(thesis_id: str, token: str, expect=200):
    r = await _call("POST", f"/thesis/{thesis_id}/submit", token)
    assert r.status_code == expect, (r.status_code, r.text)
    return r


async def main() -> None:
    try:
        await _setup()
        for name, fn in {
            "SCHEMA: 6 tables; LIBRARIAN in enum and NOT in single-holder index; partial unique indexes present": t_schema,
            "LIBRARIAN MULTI-HOLDER: a second Librarian succeeds; a second DPGS still refused": t_librarian_multi_holder,
            "CREATE: title sourced from PPW exactly; no PPW/blank PPW -> 400; second thesis -> 409; no client id fields": t_create_thesis,
            "STUDENT ISOLATION: Student B blocked (404) on GET/PATCH/submit/upload/download of Student A's thesis": t_student_isolation,
            "SUBMISSION VALIDATION: each missing precondition rejected with the right message; complete submission seeds exactly 6 ordered stages": t_submission_validation,
            "FILE VALIDATION: .docx accepted; pdf/txt/renamed-exe/empty/corrupt-zip/wrong-content-type rejected across doc types + library report": t_upload_validation,
            "FULL APPROVAL CHAIN (PG, 1 examiner): MA->HOD->Librarian(separate data-entry vs approve)->Incharge->DPGS->examiner->DPGS final->approved": t_full_approval_chain,
            "DPGS ZERO ASSIGNMENTS: approving the dpgs stage with no active External Examiner assignment is rejected": t_dpgs_zero_assignments_rejected,
            "MULTI-EXAMINER (PhD, 2 examiners): both must submit before dpgs_final_pending; no double-submit": t_multi_examiner_phd,
            "REVERT MATRIX: MA/HOD/Librarian/Incharge/DPGS each revert with a remark to the STUDENT; later stages cancelled": t_revert_matrix,
            "DPGS_FINAL REVERT BLOCKED: no revert path exists for the final DPGS stage": t_dpgs_final_revert_rejected,
            "LIBRARIAN MECHANICS: two different Librarians act on two different theses; non-Librarian 403; wrong-stage 400": t_librarian_mechanics,
            "CONFIDENTIALITY (library report): student sees the percentage but the document itself 404s; every approver can download": t_confidentiality_library_report,
            "CONFIDENTIALITY (external report): key genuinely absent pre-approval; present post-approval to student/DPGS only, never HOD/Librarian/Incharge/MA": t_confidentiality_external_report,
            "EXAMINER ACCESS: doc scope limited to 3 types; cross-student thesis/evaluation-id pairing blocked despite a real assignment on both sides": t_examiner_access_and_cross_student_authorization,
            "DEPARTMENT ISOLATION: HOD-A cannot act on/see a Dept-B student; unrelated Major Advisor cannot act": t_department_isolation,
            "IDOR/TAMPERING: foreign document/thesis ids -> 404; query params inert; extra body fields -> 422 (extra=forbid)": t_idor_and_tampering,
            "DECLARATION: Generate produces a real, dynamic, AVFU-branded PDF with no AAU text; Upload versions the SAME slot; non-owner blocked": t_declaration_generate_and_upload,
            "PG25 (MA-driven): wrong-MA blocked, Unsatisfactory is real, Satisfactory->Submit->HOD-revert->MA-regenerate->HOD-approve, IDOR, stale/reverted never satisfies anything": t_pg25_ma_driven_lifecycle_and_idor,
            "PG25 (multi-signer committee): real committee sign/IDOR/Home-Pending scoping, department-isolated HOD final approval": t_pg25_committee_multi_signer_and_department_isolation,
            "COMMITTEE LOCK: reassign/add/remove blocked (409, 'Initial Thesis') while active; unauthorized still 403 first; released after revert/approval": t_major_advisor_committee_lock,
            "CERTIFICATE I: only the real Major Advisor generates, MA approval blocked until generated, no AAU branding, regenerated (never reused) across revert/resubmission cycles": t_certificate_i_authorization_and_regeneration,
            "FINAL THESIS CLASSIFICATION: first=initial, blocked before Initial approval, second-after-approval=final (separate row, fresh data), third=rejected": t_final_thesis_classification,
            "FINAL THESIS: second creation blocked at every intermediate Initial status, not just draft": t_final_thesis_second_creation_blocked_before_approval,
            "PG-05(A)/(B): PDF-only, own Final Thesis only, cross-student blocked, wrong thesis-type rejected": t_pg05_documents,
            "PG-25(A): student generate+auto-sign, submit, MA->HOD->Incharge->DPGS, revert/regenerate, stale version blocked, IDOR, Incharge never a named signatory": t_pg25a_lifecycle_and_idor,
            "PG-25(A) multi-signer committee: real committee approval/IDOR, department-isolated HOD": t_pg25a_committee_multi_signer,
            "VIVA: MA-only Satisfactory/Unsatisfactory (real, terminal), Submit, committee->HOD->Incharge->DPGS, revert/regenerate, IDOR, Incharge never a named signatory": t_viva_lifecycle_and_idor,
            "VIVA multi-signer committee: Faculty Pending view scoped to real membership only": t_viva_committee_pending_view_and_multi_signer,
            "VIVA MA ACADEMIC YEAR/SEMESTER FILTER: genuinely derived from real CourseRegistration data, not fabricated": t_viva_ma_academic_year_semester_filter,
            "FINAL THESIS SUBMISSION GATE + MAIN CHAIN: every prerequisite checked individually; MA->HOD->Librarian->Incharge->DPGS with NO External Examiner and NO Certificate I": t_final_thesis_submission_gate_and_main_chain,
            "STUDENT WITHDRAWAL: sign-in blocked, records frozen, queues cleared, profile and restore": t_student_withdrawal,
            "OVERSIGHT: Super Admin / VC read-only list of submitted Initial + Final theses; others 403": t_oversight_list_super_admin_and_vc,
        }.items():
            await _run(name, fn)
    finally:
        await _teardown()
        async with AsyncSessionLocal() as db:
            uids = select(User.id).where(User.email.like(f"%{_TAG}@%"))
            left = {
                "users": (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"%{_TAG}@%")))).scalar_one(),
                "theses": (await db.execute(select(func.count()).select_from(Thesis).where(Thesis.student_id.in_(uids)))).scalar_one(),
                "documents": (await db.execute(select(func.count()).select_from(ThesisDocument))).scalar_one(),
                "cycles": (await db.execute(select(func.count()).select_from(ThesisApprovalCycle))).scalar_one(),
                "stages": (await db.execute(select(func.count()).select_from(ThesisApprovalStage))).scalar_one(),
                "signatures": (await db.execute(select(func.count()).select_from(ThesisSignature))).scalar_one(),
                "evaluations": (await db.execute(select(func.count()).select_from(ThesisExternalEvaluation))).scalar_one(),
                "seminar_certificates": (await db.execute(select(func.count()).select_from(ThesisSeminarCertificate))).scalar_one(),
                "seminar_certificate_signatures": (await db.execute(select(func.count()).select_from(ThesisSeminarCertificateSignature))).scalar_one(),
                "final_certificates": (await db.execute(select(func.count()).select_from(FinalCertificate))).scalar_one(),
                "final_certificate_signatures": (await db.execute(select(func.count()).select_from(FinalCertificateSignature))).scalar_one(),
                "course_registrations": (await db.execute(select(func.count()).select_from(CourseRegistration).where(CourseRegistration.student_id.in_(uids)))).scalar_one(),
                "examiners": (await db.execute(select(func.count()).select_from(ExternalExaminer).where(ExternalExaminer.email.like(f"{_PFX}%")))).scalar_one(),
                "assignments": (await db.execute(select(func.count()).select_from(ExternalExaminerAssignment))).scalar_one(),
                "committees": (await db.execute(select(func.count()).select_from(AdvisoryCommittee).where(AdvisoryCommittee.research_title == "ZZTEST thesis committee"))).scalar_one(),
                "ppw": (await db.execute(select(func.count()).select_from(Ppw).where(Ppw.student_id.in_(uids)))).scalar_one(),
                "college": (await db.execute(select(func.count()).select_from(College).where(College.name.like(f"{_LABEL}%")))).scalar_one(),
                "sessions": (await db.execute(select(func.count()).select_from(RefreshToken).where(RefreshToken.device_info == _DEVICE))).scalar_one(),
            }
            orphans = (await db.execute(select(func.count()).select_from(UserRoleAssignment).where(~UserRoleAssignment.user_id.in_(select(User.id))))).scalar_one()
        upload_leftover = _UPLOAD_ROOT.exists()
        record("cleanup: no ZZTEST_THESIS user / thesis / document / cycle / stage / signature / evaluation / examiner / assignment / committee / PPW / college / session row remains, no uploaded files remain",
               not any(left.values()) and orphans == 0 and not upload_leftover, str(left) + f" upload_dir_exists={upload_leftover}")
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
