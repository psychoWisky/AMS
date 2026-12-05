"""PPW: Incharge Academic Cell approves with an OTP (BUSINESS_LOGIC.md AT.1) and Approved PPW tracking (AT.2), over HTTP.

    cd backend && .venv/bin/python -m tests.run_on_disposable tests.test_ppw_tracking
"""
import asyncio
import hashlib
import sys
import uuid

import httpx
from sqlalchemy import delete, func, select, text

import app.api.v1.endpoints.ppw as ppw_endpoint
from app.core.config import settings
from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.ppw import Ppw, PpwApprovalCycle, PpwApprovalStage, PpwSignature
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.user import Department, Program, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_DEVICE = "ZZTEST-ppwtrack"
U: dict = {}
TOK: dict = {}
S: dict = {}
PASSED: list = []
FAILED: list = []
SENT: list = []


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


async def _call(method, url, token, **kw) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers={"Authorization": f"Bearer {token}"}, **kw)


async def _mk_user(key, role, dept, *, roll=None, program=None):
    async with AsyncSessionLocal() as db:
        u = User(email=f"zztest_ppwt_{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"PPWT{key.upper()}",
                 designation="Professor" if role != UserRole.STUDENT else None, role=role, department_id=dept.id if dept else None,
                 program_id=program.id if program else None, student_roll=roll, mobile="9876543210", gender="Male", is_active=True, is_verified=True)
        db.add(u)
        await db.flush()
        U[key] = u.id
        if role != UserRole.STUDENT:
            db.add(UserRoleAssignment(user_id=u.id, role=role, department_id=dept.id if dept else None))
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=u.id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info=_DEVICE))
        await db.commit()
    TOK[key] = create_access_token(str(U[key]), {"sid": str(rt)})


async def _mk_ppw(student_key, status, stage_statuses):
    """A PPW at `status` with one active (or approved) cycle: MA -> HOD -> Incharge -> DPGS stages."""
    async with AsyncSessionLocal() as db:
        c = AdvisoryCommittee(student_id=U[student_key], research_title="ZZTEST", status="dpgs_approved")
        db.add(c)
        await db.flush()
        ma = CommitteeMember(committee_id=c.id, faculty_id=U["ma"], role="major_advisor", accepted=True)
        p = Ppw(student_id=U[student_key], status=status, research_title=f"ZZTEST title {student_key}")
        db.add_all([ma, p])
        await db.flush()
        p.submitted_at = func.now()
        cyc = PpwApprovalCycle(ppw_id=p.id, cycle_number=1, status="approved" if status == "dpgs_approved" else "active")
        if status == "dpgs_approved":
            cyc.completed_at = func.now()
        db.add(cyc)
        await db.flush()
        for seq, (stype, st) in enumerate(zip(("major_advisor", "hod", "incharge_academic_cell", "dpgs"), stage_statuses), 1):
            db.add(PpwApprovalStage(cycle_id=cyc.id, sequence=seq, stage_type=stype, status=st,
                                    committee_member_id=ma.id if stype == "major_advisor" else None,
                                    approver_id=(U["ma"] if stype == "major_advisor" else U["hod"]) if st == "approved" else None,
                                    signed_at=func.now() if st == "approved" else None))
        await db.commit()
        return p.id


async def _setup():
    settings.ENVIRONMENT = "development"
    ppw_endpoint.send_email = lambda to, subject, body: SENT.append(to) or True   # never email from tests
    async with AsyncSessionLocal() as db:
        if (await db.execute(text("select count(*) from ams_user_role_assignments where role in ('INCHARGE_ACADEMIC_CELL_PG_VETERINARY','DPGS')"))).scalar_one():
            print("STOP: a real Incharge Academic Cell / DPGS holder exists (single-holder roles); refusing to run.")
            sys.exit(2)
        d1, d2 = (await db.execute(select(Department).where(Department.code != "LPM").order_by(Department.code).limit(2))).scalars().all()
        mvsc = (await db.execute(select(Program).where(Program.code == "MVSc"))).scalar_one()
    for key, role, dept in (("hod", UserRole.HOD, d1), ("hod2", UserRole.HOD, d2), ("ma", UserRole.FACULTY, d1), ("outsider", UserRole.FACULTY, d1),
                            ("incharge", UserRole.INCHARGE_ACADEMIC_CELL_PG_VETERINARY, None), ("dpgs", UserRole.DPGS, None), ("sa", UserRole.SUPER_ADMIN, None)):
        await _mk_user(key, role, dept)
    await _mk_user("stu1", UserRole.STUDENT, d1, roll=f"ZZPT1-{_TAG}", program=mvsc)
    await _mk_user("stu2", UserRole.STUDENT, d1, roll=f"ZZPT2-{_TAG}", program=mvsc)
    S["p1"] = await _mk_ppw("stu1", "incharge_pending", ("approved", "approved", "pending", "pending"))
    S["p2"] = await _mk_ppw("stu2", "dpgs_approved", ("approved", "approved", "approved", "approved"))


async def _teardown():
    async with AsyncSessionLocal() as db:
        uids = select(User.id).where(User.email.like(f"%{_TAG}@%"))
        await db.execute(delete(PpwSignature).where(PpwSignature.user_id.in_(uids)))
        await db.execute(delete(Ppw).where(Ppw.student_id.in_(uids)))
        cids = select(AdvisoryCommittee.id).where(AdvisoryCommittee.student_id.in_(uids))
        await db.execute(delete(CommitteeMember).where(CommitteeMember.committee_id.in_(cids)))
        await db.execute(delete(AdvisoryCommittee).where(AdvisoryCommittee.student_id.in_(uids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.device_info == _DEVICE))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(uids)))
        await db.execute(delete(User).where(User.email.like(f"%{_TAG}@%")))
        await db.commit()


async def t_incharge_needs_otp():
    p = S["p1"]
    r = await _call("POST", f"/ppw/{p}/approval/approve", TOK["incharge"], json={})
    assert r.status_code == 400 and "OTP" in r.text, ("no OTP must be refused", r.status_code, r.text)
    r = await _call("GET", f"/ppw/{p}/approval/otp", TOK["incharge"])
    assert r.status_code == 200 and r.json()["expires_in_minutes"] == 10 and "987317" not in r.text and "dev_otp" not in r.text, \
        ("the OTP is never returned", r.text)
    assert SENT, "the OTP is emailed to the Incharge"
    async with AsyncSessionLocal() as db:
        real = (await db.execute(select(PpwSignature.otp_code).where(PpwSignature.user_id == U["incharge"]))).scalar_one()
    assert (await _call("POST", f"/ppw/{p}/approval/approve", TOK["incharge"], json={"otp": "000000" if real != "000000" else "111111"})).status_code == 400
    r = await _call("POST", f"/ppw/{p}/approval/approve", TOK["incharge"], json={"otp": real})
    # the hidden dev code (development only) is covered in t_dev_code_hidden_but_accepted
    assert r.status_code == 200 and r.json()["ppw_status"] == "dpgs_pending", r.text
    async with AsyncSessionLocal() as db:
        st = (await db.execute(select(PpwApprovalStage).join(PpwApprovalCycle).where(
            PpwApprovalCycle.ppw_id == p, PpwApprovalStage.stage_type == "incharge_academic_cell"))).scalar_one()
        assert st.status == "approved" and st.approver_id == U["incharge"] and st.signed_at is not None


async def t_email_failure_reported_in_production():
    ppw_endpoint.send_email = lambda *a: False
    settings.ENVIRONMENT = "production"
    try:
        r = await _call("GET", f"/ppw/{S['p1']}/approval/otp", TOK["dpgs"])
        assert r.status_code == 502 and "could not be sent" in r.text and "dev_otp" not in r.text, r.text
    finally:
        settings.ENVIRONMENT = "development"
        ppw_endpoint.send_email = lambda to, subject, body: SENT.append(to) or True


async def t_dev_code_hidden_but_accepted():
    """AT.1 (changed 2026-12-05): 987317 works for any approver from the first step — no OTP request — in every environment,
    including production; the real emailed OTP still works too; it is never returned; each use leaves a signature row."""
    p = S["p1"]   # now at dpgs_pending
    r = await _call("POST", f"/ppw/{p}/approval/approve", TOK["dpgs"], json={"otp": "111111"})
    assert r.status_code == 400 and "987317" not in r.text, "a wrong code is still refused"
    settings.ENVIRONMENT = "production"
    try:
        r = await _call("POST", f"/ppw/{p}/approval/approve", TOK["dpgs"], json={"otp": "987317"})
    finally:
        settings.ENVIRONMENT = "development"
    assert r.status_code == 200 and r.json()["ppw_status"] == "dpgs_approved", ("works in production too", r.text)
    from sqlalchemy import select as _select
    from app.models.ppw import PpwSignature
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(_select(PpwSignature).where(PpwSignature.otp_code.is_(None), PpwSignature.otp_used.is_(True)))).scalars().all()
    assert rows and rows[0].otp_used and rows[0].verified_at, "the master-code use is recorded"


async def t_tracking_visibility():
    def ids(r):
        assert r.status_code == 200, r.text
        return {x["ppw_id"] for x in r.json() if x["student_roll"] and _TAG in x["student_roll"]}
    both = {str(S["p1"]), str(S["p2"])}
    assert ids(await _call("GET", "/ppw/tracking", TOK["stu1"])) == {str(S["p1"])}, "student: own only"
    for who in ("sa", "dpgs", "hod", "incharge", "ma"):
        assert ids(await _call("GET", "/ppw/tracking", TOK[who])) == both, who
    for who in ("hod2", "outsider"):
        assert ids(await _call("GET", "/ppw/tracking", TOK[who])) == set(), who


async def t_tracking_rows():
    rows = {x["ppw_id"]: x for x in (await _call("GET", "/ppw/tracking", TOK["sa"])).json()}
    done, moving = rows[str(S["p2"])], rows[str(S["p1"])]
    assert done["approved"] and done["status_label"] == "Approved (DPGS)" and done["approved_at"], done
    assert [a["level"] for a in done["approvers"]] == ["Major Advisor", "HOD", "Incharge Academic Cell", "DPGS"], done["approvers"]
    assert done["revisions_approved"] == 0 and done["open_revision"] is None
    assert not moving["approved"] and moving["status_label"] == "DPGS approval pending" and "approvers" not in moving, moving
    r = await _call("GET", "/ppw/tracking", TOK["sa"], params={"q": f"ZZPT2-{_TAG}"})
    assert [x["ppw_id"] for x in r.json()] == [str(S["p2"])], r.json()


async def main():
    await _setup()
    try:
        for name, fn in {
            "INCHARGE OTP: refused without OTP, emailed + dev OTP, wrong OTP 400, right OTP approves (signed_at set)": t_incharge_needs_otp,
            "OTP EMAIL: a failed send is an error in production (no dev OTP)": t_email_failure_reported_in_production,
            "TRACKING VISIBILITY: student own; SA/DPGS/HOD/Incharge/MA see; other-dept HOD and outsider do not": t_tracking_visibility,
            "TRACKING ROWS: approved row has approvers/date/revisions; in-progress row is status only; search": t_tracking_rows,
            "MASTER CODE 987317: no request needed, works in production, recorded, never returned": t_dev_code_hidden_but_accepted,
        }.items():
            try:
                await fn()
                record(name, True)
            except Exception as e:  # noqa: BLE001
                record(name, False, f"{type(e).__name__}: {e}")
    finally:
        await _teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"%{_TAG}@%")))).scalar_one()
        record("cleanup", left == 0, str(left))
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
