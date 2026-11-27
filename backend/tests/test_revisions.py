"""Revised Requests (BUSINESS_LOGIC.md AS) — post-approval revisions of Synopsis / PPW / Advisory Committee, over HTTP.

Covers: who may start; proceeding chain MA -> HOD -> Incharge (starter's step skipped); revert with remark + re-upload;
one open revision at a time; Synopsis -> new linked 'revise' row, old row visible to Super Admin only; PPW reopened
with a Super-Admin-only snapshot; committee edits gated until the proceeding is approved; a member with pending work
for the student cannot be removed; DPGS approval of the revised committee completes the revision; tracker entry.

    cd backend && .venv/bin/python -m tests.run_on_disposable tests.test_revisions
"""
import asyncio
import hashlib
import io
import shutil
import sys
import uuid
from pathlib import Path

import httpx
from sqlalchemy import delete, func, select, text

from app.core.config import settings
from app.core.revisions import mark_completed, mark_resubmitted
from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.ppw import Ppw, PpwApprovalCycle, PpwApprovalStage
from app.models.request_tracking import RequestEvent
from app.models.research import AdvisoryCommittee, CommitteeMember
from app.models.revision import RevisionRequest
from app.models.synopsis import Synopsis
from app.models.user import Department, Program, RefreshToken, User, UserRole, UserRoleAssignment

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_rev_"
_DEVICE = "ZZTEST-rev"
U: dict = {}
TOK: dict = {}
S: dict = {}
PASSED: list = []
FAILED: list = []


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


async def _call(method, url, token, **kw) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers={"Authorization": f"Bearer {token}"}, **kw)


def _pdf() -> bytes:
    from pypdf import PdfWriter
    w, buf = PdfWriter(), io.BytesIO()
    w.add_blank_page(width=200, height=200)
    w.write(buf)
    return buf.getvalue()


def _start(module, target, token, reason="ZZTEST proceeding of the committee meeting"):
    return _call("POST", "/revisions", token, data={"module": module, "target_id": str(target), "reason": reason},
                 files={"file": ("proceeding.pdf", _pdf(), "application/pdf")})


async def _mk_user(key, role, dept, *, roll=None, program=None):
    async with AsyncSessionLocal() as db:
        u = User(email=f"{_PFX}{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"REV{key.upper()}",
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


async def _setup():
    settings.ENVIRONMENT = "development"
    async with AsyncSessionLocal() as db:
        holders = (await db.execute(text("select count(*) from ams_user_role_assignments where role in ('INCHARGE_ACADEMIC_CELL_PG_VETERINARY','DPGS')"))).scalar_one()
        if holders:
            print("STOP: a real Incharge Academic Cell / DPGS holder exists (single-holder roles); refusing to run.")
            sys.exit(2)
        depts = (await db.execute(select(Department).where(Department.code != "LPM").order_by(Department.code).limit(2))).scalars().all()
        mvsc = (await db.execute(select(Program).where(Program.code == "MVSc"))).scalar_one()
    d1, d2 = depts
    for key, role, dept in (("hod", UserRole.HOD, d1), ("ma", UserRole.FACULTY, d1), ("minor", UserRole.FACULTY, d2),
                            ("outsider", UserRole.FACULTY, d1), ("incharge", UserRole.INCHARGE_ACADEMIC_CELL_PG_VETERINARY, None),
                            ("dpgs", UserRole.DPGS, None), ("sa", UserRole.SUPER_ADMIN, None)):
        await _mk_user(key, role, dept)
    await _mk_user("stu", UserRole.STUDENT, d1, roll=f"ZZREV-{_TAG}", program=mvsc)
    async with AsyncSessionLocal() as db:   # an approved committee, Synopsis and PPW for the student
        c = AdvisoryCommittee(student_id=U["stu"], research_title="ZZTEST revision title", status="dpgs_approved")
        db.add(c)
        await db.flush()
        ma = CommitteeMember(committee_id=c.id, faculty_id=U["ma"], role="major_advisor", accepted=True)
        minor = CommitteeMember(committee_id=c.id, faculty_id=U["minor"], role="member_minor", accepted=True)
        syn = Synopsis(student_id=U["stu"], synopsis_type="first", status="approved", title="ZZTEST approved synopsis",
                       intro_objectives="i", work_resume="w", technical_programme="t", collaboration="c", tentative_budget="b",
                       bibliography="x", declaration_accepted=True)
        ppw = Ppw(student_id=U["stu"], status="dpgs_approved")
        db.add_all([ma, minor, syn, ppw])
        await db.commit()
        S.update(committee=c.id, minor=minor.id, synopsis=syn.id, ppw=ppw.id)


async def _teardown():
    async with AsyncSessionLocal() as db:
        uids = select(User.id).where(User.email.like(f"%{_TAG}@%"))
        revs = (await db.execute(select(RevisionRequest.id).where(RevisionRequest.student_id.in_(uids)))).scalars().all()
        for rid in revs:
            shutil.rmtree(Path(settings.UPLOAD_DIR) / "revisions" / str(rid), ignore_errors=True)
        await db.execute(delete(RequestEvent).where(RequestEvent.request_id.in_([str(r) for r in revs] + [str(S.get("committee"))])))
        await db.execute(delete(RevisionRequest).where(RevisionRequest.student_id.in_(uids)))
        await db.execute(delete(Ppw).where(Ppw.student_id.in_(uids)))
        await db.execute(delete(Synopsis).where(Synopsis.student_id.in_(uids), Synopsis.parent_synopsis_id.is_not(None)))
        await db.execute(delete(Synopsis).where(Synopsis.student_id.in_(uids)))
        cids = select(AdvisoryCommittee.id).where(AdvisoryCommittee.student_id.in_(uids))
        await db.execute(delete(CommitteeMember).where(CommitteeMember.committee_id.in_(cids)))
        await db.execute(delete(AdvisoryCommittee).where(AdvisoryCommittee.student_id.in_(uids)))
        await db.execute(delete(RefreshToken).where(RefreshToken.device_info == _DEVICE))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(uids)))
        await db.execute(delete(User).where(User.email.like(f"%{_TAG}@%")))
        await db.commit()


async def _rev(rid) -> RevisionRequest:
    async with AsyncSessionLocal() as db:
        return await db.get(RevisionRequest, uuid.UUID(rid))


# ── Synopsis ─────────────────────────────────────────────────────────────────

async def t_synopsis_start_rules():
    assert (await _start("synopsis", S["synopsis"], TOK["ma"])).status_code == 404, "only the student starts a Synopsis revision"
    r = await _start("synopsis", S["synopsis"], TOK["stu"], reason="  ")
    assert r.status_code == 400, r.text
    r = await _start("synopsis", S["synopsis"], TOK["stu"])
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["status"] == "ma_pending" and d["revision_number"] == 1 and d["title"] == "Synopsis — Revision 1", d
    assert [s["skipped"] for s in d["steps"]] == [False, False, False]
    S["syn_rev"] = d["id"]
    assert (await _start("synopsis", S["synopsis"], TOK["stu"])).status_code == 409, "one open revision at a time"


async def t_synopsis_chain_revert_reupload():
    rid = S["syn_rev"]
    for who in ("hod", "incharge", "outsider"):
        assert (await _call("POST", f"/revisions/{rid}/approve", TOK[who])).status_code == 403, f"{who} acts out of turn"
    assert (await _call("POST", f"/revisions/{rid}/approve", TOK["ma"])).json()["status"] == "hod_pending"
    assert (await _call("POST", f"/revisions/{rid}/revert", TOK["hod"], json={"remark": " "})).status_code == 400, "remark required"
    d = (await _call("POST", f"/revisions/{rid}/revert", TOK["hod"], json={"remark": "ZZTEST sign the proceeding"})).json()
    assert d["status"] == "reverted" and d["revert_remark"] == "ZZTEST sign the proceeding"
    assert (await _call("POST", f"/revisions/{rid}/reupload", TOK["ma"], files={"file": ("p.pdf", _pdf(), "application/pdf")})).status_code == 400
    d = (await _call("POST", f"/revisions/{rid}/reupload", TOK["stu"], files={"file": ("p.pdf", _pdf(), "application/pdf")})).json()
    assert d["status"] == "ma_pending" and len(d["proceedings"]) == 2 and not any(s["approved_at"] for s in d["steps"]), d
    pdf = await _call("GET", f"/revisions/{rid}/proceedings/{d['proceedings'][0]['id']}", TOK["minor"])
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF-"), "committee members can view the proceeding"
    for who in ("ma", "hod", "incharge"):
        r = await _call("POST", f"/revisions/{rid}/approve", TOK[who])
        assert r.status_code == 200, (who, r.text)
    d = r.json()
    assert d["status"] == "editing" and d["new_target_id"], d
    S["syn_new"] = d["new_target_id"]


async def t_synopsis_new_row_and_visibility():
    me = (await _call("GET", "/synopsis/me", TOK["stu"])).json()
    assert me["id"] == S["syn_new"] and me["synopsis_type"] == "revise" and me["status"] == "draft" and me["can_edit"], me
    assert me["title"] == "ZZTEST approved synopsis", "the revised draft starts from the approved content"
    assert (await _call("GET", f"/synopsis/{S['synopsis']}", TOK["stu"])).status_code == 404, "involved users see only the new version"
    assert (await _call("GET", f"/synopsis/{S['synopsis']}", TOK["sa"])).status_code == 200, "Super Admin sees the old version"
    # the original chain's submit / DPGS-final hooks move the revision on
    async with AsyncSessionLocal() as db:
        await mark_resubmitted(db, "synopsis", uuid.UUID(S["syn_new"]))
        await db.commit()
    assert (await _rev(S["syn_rev"])).status == "resubmitted"
    async with AsyncSessionLocal() as db:
        await mark_completed(db, "synopsis", uuid.UUID(S["syn_new"]))
        await db.commit()
    assert (await _rev(S["syn_rev"])).status == "approved"


# ── PPW ──────────────────────────────────────────────────────────────────────

async def t_ppw_reopened_with_superadmin_snapshot():
    r = await _start("ppw", S["ppw"], TOK["stu"])
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    for who in ("ma", "hod", "incharge"):
        assert (await _call("POST", f"/revisions/{rid}/approve", TOK[who])).status_code == 200, who
    async with AsyncSessionLocal() as db:
        assert (await db.get(Ppw, S["ppw"])).status == "draft", "the student can edit the PPW again"
    stu_view = (await _call("GET", f"/revisions/{rid}", TOK["stu"])).json()
    sa_view = (await _call("GET", f"/revisions/{rid}", TOK["sa"])).json()
    assert "previous_version" not in stu_view and sa_view["previous_version"], "previous version is Super Admin only"
    assert sa_view["previous_version"]["status"] == "dpgs_approved"


# ── Advisory Committee ───────────────────────────────────────────────────────

async def t_committee_gated_and_hod_start_skips_hod():
    r = await _call("DELETE", f"/research/committees/{S['committee']}/members/{S['minor']}", TOK["ma"])
    assert r.status_code == 409 and "revision" in r.text, (r.status_code, r.text)
    assert (await _start("advisory_committee", S["committee"], TOK["stu"])).status_code == 403, "students cannot start a committee revision"
    r = await _start("advisory_committee", S["committee"], TOK["hod"])
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["initiator_role"] == "hod" and d["status"] == "ma_pending" and [s["skipped"] for s in d["steps"]] == [False, True, False], d
    S["com_rev"] = d["id"]
    assert (await _call("POST", f"/revisions/{d['id']}/cancel", TOK["ma"])).status_code == 400, "only the requester cancels"
    assert (await _call("POST", f"/revisions/{d['id']}/approve", TOK["ma"])).json()["status"] == "incharge_pending", "HOD step skipped"
    assert (await _call("POST", f"/revisions/{d['id']}/approve", TOK["incharge"])).json()["status"] == "editing"


async def t_member_with_pending_work_cannot_be_removed():
    async with AsyncSessionLocal() as db:
        cyc = PpwApprovalCycle(ppw_id=S["ppw"], cycle_number=1)
        db.add(cyc)
        await db.flush()
        stage = PpwApprovalStage(cycle_id=cyc.id, sequence=2, stage_type="committee_member", committee_member_id=S["minor"], status="pending")
        db.add(stage)
        await db.commit()
        S["stage"] = stage.id
    r = await _call("DELETE", f"/research/committees/{S['committee']}/members/{S['minor']}", TOK["ma"])
    assert r.status_code == 409 and "pending PPW approval" in r.text, (r.status_code, r.text)
    async with AsyncSessionLocal() as db:
        (await db.get(PpwApprovalStage, S["stage"])).status = "approved"
        await db.commit()


async def t_committee_edit_then_original_chain_completes_revision():
    async with AsyncSessionLocal() as db:   # the removal needs at least one remaining member to land on hod_pending
        db.add(CommitteeMember(committee_id=S["committee"], faculty_id=U["outsider"], role="supporting", accepted=True))
        await db.commit()
    r = await _call("DELETE", f"/research/committees/{S['committee']}/members/{S['minor']}", TOK["ma"])
    assert r.status_code == 204, r.text
    assert (await _rev(S["com_rev"])).status == "resubmitted"
    async with AsyncSessionLocal() as db:   # the HOD / Incharge stages are covered by test_advisory_committee_revision
        (await db.get(AdvisoryCommittee, S["committee"])).status = "dpgs_pending"
        await db.commit()
    r = await _call("PATCH", f"/research/committees/{S['committee']}/dpgs-approval", TOK["dpgs"], json={"approved": True})
    assert r.status_code == 200, r.text
    assert (await _rev(S["com_rev"])).status == "approved"
    assert (await _start("advisory_committee", S["committee"], TOK["ma"])).json()["revision_number"] == 2, "unlimited, numbered revisions"


async def t_lists_and_tracker():
    mine = (await _call("GET", "/revisions", TOK["stu"])).json()
    assert {r["module"] for r in mine} == {"synopsis", "ppw", "advisory_committee"}, mine
    act = (await _call("GET", "/revisions", TOK["hod"], params={"scope": "actionable"})).json()
    assert [r["title"] for r in act] == ["Advisory Committee — Revision 2"], act
    r = await _call("GET", "/requests", TOK["stu"], params={"tab": "history"})
    assert r.status_code == 200, r.text
    rows = r.json() if isinstance(r.json(), list) else r.json().get("items", r.json().get("rows", []))
    assert any(x["module"] == "revision" and x["title"].startswith("Synopsis — Revision 1") for x in rows), [(x["module"], x["title"]) for x in rows] or r.text


async def main():
    await _setup()
    try:
        for name, fn in {
            "SYNOPSIS: student only, reason + PDF required, one open at a time": t_synopsis_start_rules,
            "SYNOPSIS: MA -> HOD -> Incharge, out-of-turn 403, revert with remark, re-upload restarts, proceeding visible": t_synopsis_chain_revert_reupload,
            "SYNOPSIS: new linked 'revise' draft; old version Super Admin only; resubmit/complete hooks": t_synopsis_new_row_and_visibility,
            "PPW: reopened as draft; previous version is Super Admin only": t_ppw_reopened_with_superadmin_snapshot,
            "COMMITTEE: edits gated; HOD-started skips the HOD step; only requester cancels": t_committee_gated_and_hod_start_skips_hod,
            "COMMITTEE: a member with pending work for the student cannot be removed": t_member_with_pending_work_cannot_be_removed,
            "COMMITTEE: edit marks resubmitted, DPGS approval completes; next revision is numbered 2": t_committee_edit_then_original_chain_completes_revision,
            "LISTS + TRACKER: student list, actionable scope, Request Tracker entry": t_lists_and_tracker,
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
