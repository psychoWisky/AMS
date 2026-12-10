"""Standalone HTTP-level tests for the Request Tracker (BUSINESS_LOGIC.md AR).

    cd backend && .venv/bin/python -m tests.run_on_disposable tests.test_request_tracker
"""
import asyncio
import hashlib
import sys
import uuid
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import delete, func, select

from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.migration import MigrationApplication
from app.models.request_tracking import RequestEvent, RequestView
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.synopsis import Synopsis, SynopsisApprovalCycle, SynopsisApprovalStage
from app.models.user import Department, Program, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_rtrk_"
PASSED, FAILED = [], []
U, TOK, S = {}, {}, {}
T0 = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


async def _call(method, url, token, **kw):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers={"Authorization": f"Bearer {token}"}, **kw)


async def _mk(key, role, dept=None, program=None):
    async with AsyncSessionLocal() as db:
        u = User(email=f"{_PFX}{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"RT{key.upper()}", role=role,
                 department_id=dept.id if dept else None, program_id=program.id if program else None, is_active=True, is_verified=True)
        db.add(u)
        await db.flush()
        U[key] = u.id
        a = None
        if role != UserRole.STUDENT:
            a = UserRoleAssignment(user_id=u.id, role=role, department_id=dept.id if dept and role in (UserRole.HOD, UserRole.FACULTY) else None)
            db.add(a)
            await db.flush()
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=u.id, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info="ZZTEST-rtrk",
                            active_role_assignment_id=a.id if a else None))
        await db.commit()
    TOK[key] = create_access_token(str(U[key]), {"sid": str(rt)})


async def _setup():
    async with AsyncSessionLocal() as db:
        d1, d2 = (await db.execute(select(Department).order_by(Department.code).limit(2))).scalars().all()
        pg = (await db.execute(select(Program).where(Program.code == "MVSc"))).scalar_one()
    S.update(D1=d1, D2=d2)
    await _mk("stu", UserRole.STUDENT, d1, pg)
    await _mk("ma", UserRole.FACULTY, d1)
    await _mk("hod1", UserRole.HOD, d1)
    await _mk("hod2", UserRole.HOD, d2)
    await _mk("x", UserRole.FACULTY, d1)
    await _mk("sa", UserRole.SUPER_ADMIN)
    await _mk("inc", UserRole.INCHARGE_ACADEMIC_CELL_PG_VETERINARY)
    await _mk("reg", UserRole.REGISTRAR)
    h = lambda n: T0 + timedelta(hours=n)  # noqa: E731
    async with AsyncSessionLocal() as db:
        # Synopsis: round 1 MA approved, HOD reverted; round 2 (resubmitted) MA approved, now at HOD.
        s = Synopsis(student_id=U["stu"], synopsis_type="first", title="ZZTEST tracked synopsis", status="hod_pending")
        db.add(s)
        await db.flush()
        S["syn"] = str(s.id)
        c1 = SynopsisApprovalCycle(synopsis_id=s.id, cycle_number=1, status="reverted", submitted_at=h(0), reverted_at=h(2), revert_remark="Fix objectives")
        c2 = SynopsisApprovalCycle(synopsis_id=s.id, cycle_number=2, status="active", submitted_at=h(3))
        db.add_all([c1, c2])
        await db.flush()
        mk = lambda c, seq, typ, label, status, **kw: SynopsisApprovalStage(cycle_id=c.id, sequence=seq, stage_type=typ, role_label=label, status=status, **kw)  # noqa: E731
        db.add_all([
            mk(c1, 1, "major_advisor", "Major Advisor", "approved", assignee_id=U["ma"], approver_id=U["ma"], acted_at=h(1)),
            mk(c1, 2, "hod", "Head of the Department", "reverted", approver_id=U["hod1"], acted_at=h(2), remark="Fix objectives"),
            mk(c1, 3, "dpgs", "DPGS", "cancelled"),
            mk(c2, 1, "major_advisor", "Major Advisor", "approved", assignee_id=U["ma"], approver_id=U["ma"], acted_at=h(4)),
            mk(c2, 2, "hod", "Head of the Department", "pending"),
            mk(c2, 3, "incharge_academic_cell", "Incharge Academic Cell", "pending"),
            mk(c2, 4, "dpgs", "DPGS", "pending"),
        ])
        m = MigrationApplication(student_id=U["stu"], status="rejected", student_name_snapshot="ZZTEST", submitted_at=h(5),
                                 decided_by=U["reg"], decided_at=h(6), decision_remark="Fees unpaid")
        db.add(m)
        committee = AdvisoryCommittee(student_id=U["stu"], research_title="ZZTEST committee", status="hod_pending")
        db.add(committee)
        await db.flush()
        S["mig"], S["com"] = str(m.id), str(committee.id)
        db.add(CommitteeMember(committee_id=committee.id, faculty_id=U["ma"], role="major_advisor", accepted=True))
        db.add_all([RequestEvent(module="advisory_committee", request_id=str(committee.id), action="submitted", stage_label="Committee created", actor_id=U["hod1"], created_at=h(7)),
                    RequestEvent(module="advisory_committee", request_id=str(committee.id), action="accepted", stage_label="Major Advisor", actor_id=U["ma"], created_at=h(8))])
        await db.commit()


async def _teardown():
    async with AsyncSessionLocal() as db:
        ids = list(U.values())
        await db.execute(delete(RequestView).where(RequestView.user_id.in_(ids)))
        await db.execute(delete(RequestEvent).where(RequestEvent.request_id.in_([S.get("com", "")])))
        await db.execute(delete(AdvisoryCommittee).where(AdvisoryCommittee.student_id.in_(ids)))
        await db.execute(delete(MigrationApplication).where(MigrationApplication.student_id.in_(ids)))
        await db.execute(delete(Synopsis).where(Synopsis.student_id.in_(ids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(ids)))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(ids)))
        await db.execute(delete(User).where(User.email.like(f"{_PFX}%")))
        await db.commit()


async def _ids(key, tab, module=None):
    r = await _call("GET", "/requests", TOK[key], params={"tab": tab, **({"module": module} if module else {})})
    assert r.status_code == 200, r.text
    return {x["id"] for x in r.json()}


async def t_timeline_continuous():
    r = await _call("GET", f"/requests/synopsis/{S['syn']}", TOK["stu"])
    assert r.status_code == 200, r.text
    d = r.json()
    steps = [(e["action"], e["stage"]) for e in d["timeline"]]
    assert steps == [("submitted", "Submitted"), ("approved", "Major Advisor"), ("reverted", "Head of the Department"),
                     ("resubmitted", "Submitted"), ("approved", "Major Advisor")], steps
    assert d["timeline"][2]["remark"] == "Fix objectives" and d["timeline"][2]["by"].endswith("RTHOD1")
    assert d["state"] == "in_progress" and d["resubmitted"] is True and d["current_stage"] == "Head of the Department"
    assert d["steps_total"] == 4 and d["steps_done"] == 1 and d["steps_left"] == 3
    assert d["href"] == "/synopsis"


async def t_visibility_and_tabs():
    syn = S["syn"]
    assert syn in await _ids("hod1", "new"), "waiting for HOD1, not opened yet"
    assert syn not in await _ids("hod1", "pending")
    assert (await _call("GET", f"/requests/synopsis/{syn}", TOK["hod1"])).json()["waiting_for_me"] is True
    assert syn not in await _ids("hod1", "new") and syn in await _ids("hod1", "pending"), "opened -> Pending"
    assert syn in await _ids("hod1", "revised") and syn in await _ids("hod1", "history")
    assert syn in await _ids("stu", "pending") and syn in await _ids("stu", "revised")
    assert syn not in await _ids("ma", "pending") and syn in await _ids("ma", "history"), "MA already acted: history, not pending"
    assert syn in await _ids("sa", "pending") and syn in await _ids("inc", "history"), "oversight sees it"
    for key in ("hod2", "x", "reg"):
        assert syn not in await _ids(key, "history"), key
        assert (await _call("GET", f"/requests/synopsis/{syn}", TOK[key])).status_code == 404, key


async def t_rejected_and_logged():
    mig = S["mig"]
    assert mig in await _ids("stu", "rejected") and mig in await _ids("reg", "rejected")
    assert mig not in await _ids("hod1", "history")
    d = (await _call("GET", f"/requests/migration/{mig}", TOK["stu"])).json()
    assert [e["action"] for e in d["timeline"]] == ["submitted", "rejected"] and d["timeline"][1]["remark"] == "Fees unpaid"
    com = S["com"]
    assert com in await _ids("hod1", "new", "advisory_committee")
    d = (await _call("GET", f"/requests/advisory_committee/{com}", TOK["hod1"])).json()
    assert [e["action"] for e in d["timeline"]] == ["submitted", "accepted"] and d["current_stage"] == "HOD"
    # a REAL workflow action writes to the log: HOD approves the committee through its own endpoint
    r = await _call("PATCH", f"/research/committees/{com}/hod-approval", TOK["hod1"], json={"approved": True})
    assert r.status_code == 200, r.text
    d = (await _call("GET", f"/requests/advisory_committee/{com}", TOK["stu"])).json()
    assert [(e["action"], e["stage"]) for e in d["timeline"]][-1] == ("approved", "HOD") and d["timeline"][-1]["by"].endswith("RTHOD1")
    assert d["current_stage"] == "Incharge Academic Cell" and com in await _ids("inc", "new", "advisory_committee")
    summary = (await _call("GET", "/requests/summary", TOK["stu"])).json()
    assert summary["counts"]["rejected"] >= 1 and summary["counts"]["history"] >= 3
    assert {m["key"] for m in summary["modules"]} >= {"synopsis", "migration", "advisory_committee"}
    # "work to do": the Incharge's summary lists the committee as New; the student (who only waits) has none for it
    inc = (await _call("GET", "/requests/summary", TOK["inc"])).json()
    assert any(x["id"] == com and x["is_new"] and x["href"] for x in inc["action"]) and inc["action_total"] >= 1
    assert not any(x["id"] == com for x in summary["action"])


async def main():
    try:
        await _setup()
        for name, fn in {
            "TIMELINE: one continuous timeline across revert + resubmission; current stage, steps left, remark, link": t_timeline_continuous,
            "TABS/VISIBILITY: New -> Pending once opened; Revised; history for past approvers; student, oversight; outsiders 404": t_visibility_and_tabs,
            "REJECTED + EVENT LOG: Migration rejection tab and timeline; Advisory Committee from the event log; summary counts": t_rejected_and_logged,
        }.items():
            try:
                await fn()
                record(name, True)
            except Exception as e:  # noqa: BLE001
                import traceback
                record(name, False, f"{type(e).__name__}: {e} @ {traceback.extract_tb(e.__traceback__)[-1].lineno}")
    finally:
        await _teardown()
        async with AsyncSessionLocal() as db:
            left = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{_PFX}%")))).scalar_one()
        record("cleanup", left == 0, str(left))
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    asyncio.run(main())
