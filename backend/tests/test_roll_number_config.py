"""Standalone tests for configurable roll-number generation (`YEAR-CODE-SEQUENCE`).

Covers: Roll Number Configuration admin API (Super Admin only, one active config per
College+Programme, shared codes, valid College-Programme pairs only, no hard delete);
generation (year from the label, padding, >999, per-year reset, shared (year, code) counter,
lazy initialisation from existing rolls, legacy shapes ignored, concurrency); the real
Orientation selection endpoint (clear 4xx and nothing partial when a prerequisite is missing);
existing-data protection (recode / deactivate / candidate edit never change stored rolls);
manual roll edits (uniqueness incl. `-7` vs `-007`, audit trail, counter respected).

Everything is synthetic: `zztest_rnc_` users/candidates, `ZZRNC<tag>` colleges/codes, far-future
years (2031+) — all removed in `finally`. Emails are stubbed.

Run with:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_roll_number_config
"""
import asyncio
import hashlib
import sys
import uuid
from datetime import date

import httpx
from sqlalchemy import delete, func, select, text
from sqlalchemy.exc import IntegrityError

from app.api.v1.endpoints import orientation as orientation_module
from app.core import roll_number as rn
from app.core.security import create_access_token
from app.db.base import AsyncSessionLocal
from app.main import app
from app.models.academic import AcademicCalendar
from app.models.audit import AuditLog
from app.models.orientation import OrientationCandidate, RollNumberConfig, RollNumberSequence
from app.models.user import (College, CollegeProgram, Department, Program, ProgramDepartment, RefreshToken, User,
                             UserRole, UserRoleAssignment)

_TAG = uuid.uuid4().hex[:6]
_PFX = "zztest_rnc_"
_LABEL = "ZZTEST_RNC"
_DEVICE = "ZZTEST-rnc"
_U = _TAG.upper()
CODE_A, CODE_B, CODE_C = f"ZZ{_U}A", f"ZZ{_U}B", f"ZZ{_U}C"

PASSED: list[str] = []
FAILED: list[tuple[str, str]] = []
S: dict = {}
TOK: dict = {}
_N = [0]


def record(name, ok, detail=""):
    (PASSED if ok else FAILED).append(name if ok else (name, detail))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + (f" — {detail}" if detail and not ok else ""))


async def _call(method, url, token, **kw) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120) as c:
        return await c.request(method, f"/api/v1{url}", headers=headers, **kw)


async def _session(uid) -> str:
    async with AsyncSessionLocal() as db:
        rt = uuid.uuid4()
        db.add(RefreshToken(id=rt, user_id=uid, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info=_DEVICE))
        await db.commit()
    return create_access_token(str(uid), {"sid": str(rt)})


async def _mk_user(key, role, dept=None):
    async with AsyncSessionLocal() as db:
        u = User(email=f"{_PFX}{key}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"RNC{key}", role=role,
                 department_id=dept.id if dept else None, is_active=True, is_verified=True, mobile="9876543210")
        db.add(u)
        await db.flush()
        db.add(UserRoleAssignment(user_id=u.id, role=role, department_id=dept.id if dept and role in (UserRole.HOD, UserRole.FACULTY) else None))
        await db.commit()
        uid = u.id
    TOK[key] = await _session(uid)


async def _cfg(college, program, code, token=None):
    return await _call("POST", "/admin/roll-number-configs", token or TOK["sa"],
                       json={"college_id": str(college), "program_id": str(program), "code": code})


async def _with_rolls(*rolls):
    async with AsyncSessionLocal() as db:
        for r in rolls:
            _N[0] += 1
            db.add(User(email=f"{_PFX}r{_N[0]}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"R{_N[0]}", role=UserRole.STUDENT,
                        student_roll=r, is_active=True, is_verified=True))
        await db.commit()


async def _alloc(year, code) -> int:
    async with AsyncSessionLocal() as db:
        n = await rn.allocate_next(db, year, code)
        await db.commit()
        return n


async def _new_candidate(n, label, college, program, calendar_id=None, expect=201):
    body = {"first_name": "ZZTEST", "last_name": f"Cand{n}", "personal_email": f"{_PFX}c{n}_{_TAG}@example.com", "mobile": "9876543210",
            "avfu_email": f"{_PFX}c{n}_{_TAG}@avfu.ac.in", "academic_year": label, "college_id": str(college),
            "program_id": str(program), "department_id": str((S["D2"] if program == S["P2"].id else S["D1"]).id)}
    if calendar_id:
        body["academic_calendar_id"] = str(calendar_id)
    r = await _call("POST", "/orientation/candidates", TOK["sa"], json=body)
    assert r.status_code == expect, r.text
    return r.json().get("id")


async def _select(cid):
    assert (await _call("PATCH", f"/orientation/candidates/{cid}/attendance", TOK["sa"], params={"status": "present"})).status_code == 200
    return await _call("PATCH", f"/orientation/candidates/{cid}/selection", TOK["sa"], params={"status": "selected"})


async def _cand_row(cid):
    async with AsyncSessionLocal() as db:
        c = (await db.execute(select(OrientationCandidate).where(OrientationCandidate.id == uuid.UUID(cid)))).scalar_one()
        u = await db.get(User, c.student_user_id) if c.student_user_id else None
        return c, (u.student_roll if u else None), (u.id if u else None)


async def _select_ok(n, label, college, program, **kw):
    cid = await _new_candidate(n, label, college, program, **kw)
    r = await _select(cid)
    assert r.status_code == 200, r.text
    c, roll, uid = await _cand_row(cid)
    assert c.roll_no == roll, "candidate and student rolls must be synchronised"
    return cid, roll, uid


_CAND = [100]


def _n():
    _CAND[0] += 1
    return _CAND[0]


# ── configuration API ───────────────────────────────────────────────────────

async def t_config_crud_and_activation():
    r = await _cfg(S["CA"], S["P1"].id, CODE_A.lower())
    assert r.status_code == 201, r.text
    cfg = r.json()
    assert cfg["code"] == CODE_A and cfg["is_active"] and cfg["has_issued"] is False and cfg["college_code"], cfg
    S["CFG_A"] = cfg["id"]
    r = await _call("GET", "/admin/roll-number-configs", TOK["sa"])
    assert r.status_code == 200 and any(x["id"] == S["CFG_A"] for x in r.json())
    r = await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"code": CODE_C})
    assert r.status_code == 200 and r.json()["code"] == CODE_C, r.text
    r = await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"code": CODE_A, "is_active": False})
    assert r.status_code == 200 and r.json()["is_active"] is False and r.json()["code"] == CODE_A
    r = await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"is_active": True})
    assert r.status_code == 200 and r.json()["is_active"] is True


async def t_unauthorised_roles_cannot_manage():
    for key in ("faculty", "hod", "student"):
        assert (await _call("GET", "/admin/roll-number-configs", TOK[key])).status_code == 403, key
        r = await _cfg(S["CA"], S["P1"].id, CODE_B, TOK[key])
        assert r.status_code == 403, (key, r.status_code)
        assert (await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK[key], json={"is_active": False})).status_code == 403, key
    assert (await _call("GET", "/admin/roll-number-configs", None)).status_code in (401, 403)


async def t_duplicate_active_pair_rejected_and_reactivation_guard():
    r = await _cfg(S["CA"], S["P1"].id, CODE_B)
    assert r.status_code == 409, r.text
    assert (await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"is_active": False})).status_code == 200
    r = await _cfg(S["CA"], S["P1"].id, CODE_B)           # allowed once the old one is inactive
    assert r.status_code == 201, r.text
    S["CFG_A2"] = r.json()["id"]
    r = await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"is_active": True})
    assert r.status_code == 409, "reactivating while another active config exists for the pair must be rejected"
    # restore: A active again with code A, A2 inactive
    assert (await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A2']}", TOK["sa"], json={"is_active": False})).status_code == 200
    assert (await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"is_active": True})).status_code == 200
    # database-level guarantee (bypassing the API)
    async with AsyncSessionLocal() as db:
        db.add(RollNumberConfig(college_id=S["CA"], program_id=S["P1"].id, code="ZZDUP", is_active=True))
        try:
            await db.commit()
            raise AssertionError("partial unique index did not block a second active config for the pair")
        except IntegrityError:
            await db.rollback()


async def t_shared_code_allowed():
    r = await _cfg(S["CB"], S["P1"].id, CODE_A)
    assert r.status_code == 201, r.text
    S["CFG_B"] = r.json()["id"]


async def t_invalid_pair_and_code_rejected():
    r = await _cfg(S["CC"], S["P1"].id, CODE_B)           # CC has no College-Programme association
    assert r.status_code == 400, r.text
    for bad in ("A-B", "a b", "", "X" * 21, "VMK!"):
        r = await _cfg(S["CB"], S["P2"].id, bad)
        assert r.status_code == 422, (bad, r.status_code)
    r = await _cfg(uuid.uuid4(), S["P1"].id, CODE_B)
    assert r.status_code == 404


async def t_no_hard_delete():
    r = await _call("DELETE", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"])
    assert r.status_code == 405, r.status_code


# ── generation ──────────────────────────────────────────────────────────────

async def t_year_extraction():
    assert rn.extract_year("2025-26") == 2025
    assert rn.extract_year("2026-27 (PhD, Phase-I)") == 2026
    assert rn.extract_year("2025-26 (Phase-II)") == 2025
    assert rn.extract_year("2026") == 2026
    for bad in ("", "Phase-II", "26-27", "12345", None):
        try:
            rn.extract_year(bad)
            raise AssertionError(f"{bad!r} must be rejected")
        except rn.RollNumberError as e:
            assert e.status_code == 422


async def t_padding_and_expansion():
    assert [rn.format_roll(2031, "V", n) for n in (1, 9, 99, 999, 1000, 12345)] == [
        "2031-V-001", "2031-V-009", "2031-V-099", "2031-V-999", "2031-V-1000", "2031-V-12345"]
    async with AsyncSessionLocal() as db:
        db.add(RollNumberSequence(year=2032, code=CODE_C, last_value=998))
        await db.commit()
    assert [await _alloc(2032, CODE_C) for _ in range(3)] == [999, 1000, 1001], "no hard limit at 999"


async def t_lazy_initialisation_and_legacy_shapes():
    y = 2033
    # padded + unpadded suffixes are the same number; legacy / look-alike shapes never count
    await _with_rolls(f"{y}-{CODE_B}-7", f"{y}-{CODE_B}-044", f"{y}-{CODE_B}-5x", f"{y}-{CODE_B}-", f"{y}-{CODE_B}X-900",
                      f"{y + 1}-{CODE_B}-800", f"{y}-{CODE_B}-٣", f"{y}-{CODE_B}--3", f"{y}-{CODE_B}-1.5")
    assert await _alloc(y, CODE_B) == 45, "highest valid suffix is 44 (7 and 044 are numbers 7 and 44)"
    assert await _alloc(y, CODE_B) == 46
    assert await _alloc(y + 5, CODE_B) == 1, "a year with no matching rolls starts at 001"
    assert await _alloc(y, f"{CODE_B}Q") == 1, "a different code has its own counter"


async def t_new_year_resets_sequence():
    assert await _alloc(2034, CODE_A) == 1 and await _alloc(2034, CODE_A) == 2 and await _alloc(2035, CODE_A) == 1


async def t_concurrent_allocation_no_duplicates():
    y, code, n = 2036, f"ZZ{_U}K", 12

    async def worker(i):
        async with AsyncSessionLocal() as db:
            num = await rn.allocate_next(db, y, code)
            db.add(User(email=f"{_PFX}k{i}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name=f"K{i}", role=UserRole.STUDENT,
                        student_roll=rn.format_roll(y, code, num), is_active=True, is_verified=True))
            await db.commit()
            return num
    nums = await asyncio.gather(*[worker(i) for i in range(n)])
    assert sorted(nums) == list(range(1, n + 1)), nums
    async with AsyncSessionLocal() as db:
        rolls = (await db.execute(select(User.student_roll).where(User.student_roll.startswith(f"{y}-{code}-")))).scalars().all()
    assert len(set(rolls)) == len(rolls) == n


# ── Orientation selection (real endpoint) ───────────────────────────────────

async def t_selection_generates_configured_roll_and_shares_counter():
    label = "2037-38"
    cid1, r1, _ = await _select_ok(_n(), label, S["CA"], S["P1"].id)
    assert r1 == f"2037-{CODE_A}-001", r1
    c1, _, _ = await _cand_row(cid1)
    assert str(c1.roll_config_id) == S["CFG_A"]
    cid2, r2, _ = await _select_ok(_n(), label, S["CB"], S["P1"].id)      # CB+P1 shares CODE_A
    assert r2 == f"2037-{CODE_A}-002", r2
    _, r3, _ = await _select_ok(_n(), "2038-39", S["CA"], S["P1"].id)    # new year restarts
    assert r3 == f"2038-{CODE_A}-001", r3
    rows = {x["id"]: x for x in (await _call("GET", "/admin/roll-number-configs", TOK["sa"])).json()}
    assert rows[S["CFG_A"]]["has_issued"] is True and rows[S["CFG_A"]]["issued_count"] == 2
    S["ROLLS"] = {"r1": r1, "r2": r2, "cid1": cid1}


async def t_missing_config_blocks_selection_without_partial_state():
    cid = await _new_candidate(_n(), "2039-40", S["CB"], S["P2"].id)      # no config for CB+P2
    r = await _select(cid)
    assert r.status_code == 409 and "Roll Number Configuration" in r.json()["detail"], r.text
    c, roll, uid = await _cand_row(cid)
    assert c.selection_status == "pending" and c.roll_no is None and c.student_user_id is None and uid is None
    async with AsyncSessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(User).where(User.email == f"{_PFX}c{_CAND[0]}_{_TAG}@avfu.ac.in"))).scalar_one() == 0
        assert (await db.execute(select(func.count()).select_from(RollNumberSequence).where(RollNumberSequence.year == 2039))).scalar_one() == 0


async def t_inactive_config_blocks_selection():
    r = await _cfg(S["CB"], S["P2"].id, CODE_B)
    assert r.status_code == 201, r.text
    cfg_id = r.json()["id"]
    assert (await _call("PUT", f"/admin/roll-number-configs/{cfg_id}", TOK["sa"], json={"is_active": False})).status_code == 200
    cid = await _new_candidate(_n(), "2039-40", S["CB"], S["P2"].id)
    r = await _select(cid)
    assert r.status_code == 409, r.text
    assert (await _cand_row(cid))[0].selection_status == "pending"
    S["CFG_B2"] = cfg_id


async def t_missing_or_invalid_year_blocks_selection():
    cid = await _new_candidate(_n(), "NOYEARHERE", S["CA"], S["P1"].id)
    r = await _select(cid)
    assert r.status_code == 422 and "four-digit year" in r.json()["detail"], r.text
    c, _, uid = await _cand_row(cid)
    assert c.selection_status == "pending" and uid is None


async def t_calendar_reference_stored_and_validated():
    cid = await _new_candidate(_n(), S["CAL"].academic_year, S["CA"], S["P1"].id, calendar_id=S["CAL"].id)
    assert (await _cand_row(cid))[0].academic_calendar_id == S["CAL"].id
    await _new_candidate(_n(), "2031", S["CA"], S["P1"].id, calendar_id=S["CAL"].id, expect=400)       # label/calendar mismatch
    await _new_candidate(_n(), "2031", S["CA"], S["P1"].id, calendar_id=uuid.uuid4(), expect=404)
    _, roll, _ = await _select_ok(_n(), S["CAL"].academic_year, S["CA"], S["P1"].id, calendar_id=S["CAL"].id)
    assert roll.startswith(f"2040-{CODE_A}-"), roll           # label "2040-41 ZZ.." -> 2040 (calendar start_date is 2099 on purpose)
    # legacy candidate (no calendar) still selects from its label, and stays unreferenced
    cid_l, roll_l, _ = await _select_ok(_n(), "2041-42", S["CA"], S["P1"].id)
    assert roll_l == f"2041-{CODE_A}-001" and (await _cand_row(cid_l))[0].academic_calendar_id is None


# ── existing-data protection ────────────────────────────────────────────────

async def t_config_changes_never_touch_existing_rolls():
    async def snapshot():
        async with AsyncSessionLocal() as db:
            return sorted((await db.execute(select(User.student_roll).where(User.email.like(f"{_PFX}c%")))).scalars().all()), \
                   sorted((await db.execute(select(OrientationCandidate.roll_no).where(OrientationCandidate.personal_email.like(f"{_PFX}c%"),
                                                                                      OrientationCandidate.roll_no.is_not(None)))).scalars().all())
    before = await snapshot()
    assert before[0] and before[0] == before[1]
    # CODE IMMUTABILITY: CFG_A has issued rolls, so its code can no longer change...
    r = await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"code": f"ZZ{_U}R"})
    assert r.status_code == 409 and "cannot be changed" in r.json()["detail"], r.text
    assert (await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"code": CODE_A})).status_code == 200, "same code is a no-op"
    # ...but activation/deactivation still works and never touches stored rolls
    for payload in ({"is_active": False}, {"is_active": True}):
        assert (await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json=payload)).status_code == 200
        assert await snapshot() == before, f"stored rolls changed after config update {payload}"
    rows = {x["id"]: x for x in (await _call("GET", "/admin/roll-number-configs", TOK["sa"])).json()}
    issued_before = rows[S["CFG_A"]]["issued_count"]
    assert rows[S["CFG_A"]]["code"] == CODE_A and issued_before >= 2
    # a different code needs a NEW configuration: deactivate the old one, create the new one
    assert (await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"is_active": False})).status_code == 200
    r = await _cfg(S["CA"], S["P1"].id, f"ZZ{_U}R")
    assert r.status_code == 201, r.text
    new_id = r.json()["id"]
    _, roll, _ = await _select_ok(_n(), "2037-38", S["CA"], S["P1"].id)
    assert roll == f"2037-ZZ{_U}R-001", roll
    rows = {x["id"]: x for x in (await _call("GET", "/admin/roll-number-configs", TOK["sa"])).json()}
    assert rows[new_id]["issued_count"] == 1 and rows[S["CFG_A"]]["issued_count"] == issued_before, "issued counts stay accurate per configuration"
    assert (await _call("PUT", f"/admin/roll-number-configs/{new_id}", TOK["sa"], json={"is_active": False})).status_code == 200
    assert (await _call("PUT", f"/admin/roll-number-configs/{S['CFG_A']}", TOK["sa"], json={"is_active": True})).status_code == 200
    # the new roll was issued by the new configuration; old candidates still reference the old one
    assert S["ROLLS"]["cid1"] and str((await _cand_row(S["ROLLS"]["cid1"]))[0].roll_config_id) == S["CFG_A"]


async def t_candidate_edit_does_not_regenerate_roll():
    cid = S["ROLLS"]["cid1"]
    c, roll, _ = await _cand_row(cid)
    r = await _call("PUT", f"/orientation/candidates/{cid}", TOK["sa"], json={
        "first_name": "ZZTEST", "last_name": "Edited", "personal_email": c.personal_email, "mobile": "9876543210",
        "avfu_email": c.avfu_email, "academic_year": "2037-38", "college_id": str(S["CA"]), "program_id": str(S["P1"].id),
        "department_id": str(S["D1"].id)})
    assert r.status_code == 400, "a selected candidate cannot be edited"
    c2, roll2, _ = await _cand_row(cid)
    assert (c2.roll_no, roll2) == (c.roll_no, roll) == (roll, roll)
    # a pending candidate can be edited and never receives a roll from editing
    pid = await _new_candidate(_n(), "2042-43", S["CA"], S["P1"].id)
    pc = (await _cand_row(pid))[0]
    r = await _call("PUT", f"/orientation/candidates/{pid}", TOK["sa"], json={
        "first_name": "ZZTEST", "last_name": "Edited2", "personal_email": pc.personal_email, "mobile": "9876543210",
        "avfu_email": pc.avfu_email, "academic_year": "2042-43", "college_id": str(S["CA"]), "program_id": str(S["P1"].id),
        "department_id": str(S["D1"].id)})
    assert r.status_code == 200, r.text
    assert (await _cand_row(pid))[0].roll_no is None


# ── manual edits ────────────────────────────────────────────────────────────

async def _audit_rows(student_id):
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(AuditLog).where(AuditLog.entity_id == str(student_id),
                                                        AuditLog.action == "student_roll_manual_change").order_by(AuditLog.created_at))).scalars().all()


async def t_manual_edit_audited_synced_and_unique():
    cid, roll, uid = await _select_ok(_n(), "2043-44", S["CA"], S["P1"].id)
    assert roll == f"2043-{CODE_A}-001"
    new = f"2043-{CODE_A}-050"
    # a reason is mandatory, and the new value must be canonical YEAR-CODE-NNN
    r = await _call("PATCH", f"/students/{uid}", TOK["sa"], json={"student_roll": new})
    assert r.status_code == 422 and "reason" in r.json()["detail"].lower(), r.text
    for bad in (f"ZZTEST-EDITED-{_TAG}", f"2043-{CODE_A.lower()}-050", f"2043-{CODE_A}-50", f"2043-{CODE_A}-0050", f"2043-{CODE_A}-000", "43-X-001"):
        r = await _call("PATCH", f"/students/{uid}", TOK["sa"], json={"student_roll": bad, "student_roll_reason": "format check"})
        assert r.status_code == 422, (bad, r.status_code, r.text)
    assert (await _cand_row(cid))[1] == roll and len(await _audit_rows(uid)) == 0, "rejected edits change and audit nothing"
    r = await _call("PATCH", f"/students/{uid}", TOK["sa"], json={"student_roll": new, "student_roll_reason": "Correct the sequence per admission register"})
    assert r.status_code == 200, r.text
    c, roll_now, _ = await _cand_row(cid)
    assert roll_now == new and c.roll_no == new, "candidate copy stays synchronised"
    rows = await _audit_rows(uid)
    assert len(rows) == 1 and rows[0].old_value == {"student_roll": roll} and rows[0].new_value == {"student_roll": new}
    assert rows[0].user_id == S["ADMIN"] and rows[0].created_at is not None
    assert rows[0].metadata_["reason"] == "Correct the sequence per admission register" and rows[0].metadata_["candidate_roll_synced"] is True
    async with AsyncSessionLocal() as db:
        seq = (await db.execute(select(RollNumberSequence.last_value).where(RollNumberSequence.year == 2043, RollNumberSequence.code == CODE_A))).scalar_one()
    assert seq >= 50, "the (year, code) counter advanced to the manually assigned number"
    # the generator now respects the manually assigned number
    _, nxt, uid2 = await _select_ok(_n(), "2043-44", S["CA"], S["P1"].id)
    assert nxt == f"2043-{CODE_A}-051", nxt
    # exact duplicate and numerically-equal legacy duplicate are rejected
    r = await _call("PATCH", f"/students/{uid2}", TOK["sa"], json={"student_roll": new, "student_roll_reason": "duplicate check"})
    assert r.status_code == 409, r.text
    await _with_rolls(f"2043-{CODE_A}-7")            # an unpadded legacy-style roll
    r = await _call("PATCH", f"/students/{uid2}", TOK["sa"], json={"student_roll": f"2043-{CODE_A}-007", "student_roll_reason": "duplicate check"})
    assert r.status_code == 409, "007 is the same number as the existing -7"
    assert len(await _audit_rows(uid2)) == 0, "rejected edits are not audited"
    # unrelated edit leaves roll and audit untouched (no reason needed)
    assert (await _call("PATCH", f"/students/{uid2}", TOK["sa"], json={"mobile": "9000000000"})).status_code == 200
    assert (await _cand_row(cid))[1] == new and len(await _audit_rows(uid2)) == 0
    # sending the unchanged roll is not a change
    assert (await _call("PATCH", f"/students/{uid}", TOK["sa"], json={"student_roll": new})).status_code == 200
    assert len(await _audit_rows(uid)) == 1


async def t_legacy_roll_correction_by_super_admin():
    legacy = f"2025-ZZ{_U}L-13(II)"          # a legacy shape no generator ever counted
    await _with_rolls(legacy)
    async with AsyncSessionLocal() as db:
        uid = (await db.execute(select(User.id).where(User.student_roll == legacy))).scalar_one()
    assert (await _alloc(2025, f"ZZ{_U}L")) == 1, "legacy shapes are not counted (and nothing was converted automatically)"
    async with AsyncSessionLocal() as db:
        assert (await db.get(User, uid)).student_roll == legacy
    target = f"2025-ZZ{_U}L-013"
    for key in ("faculty", "hod", "student"):
        assert (await _call("PATCH", f"/students/{uid}", TOK[key], json={"student_roll": target, "student_roll_reason": "no access"})).status_code == 403, key
    r = await _call("PATCH", f"/students/{uid}", TOK["sa"], json={"student_roll": target, "student_roll_reason": "Legacy roll converted to the new format"})
    assert r.status_code == 200, r.text
    rows = await _audit_rows(uid)
    assert len(rows) == 1 and rows[0].old_value == {"student_roll": legacy} and rows[0].new_value == {"student_roll": target}
    assert rows[0].metadata_["reason"].startswith("Legacy roll")
    assert (await _alloc(2025, f"ZZ{_U}L")) == 14, "the (year, code) counter advanced past the corrected number"


async def t_batches_share_one_sequence_and_duplicate_labels_keep_ids():
    ca, cb, d1, d2 = S["CAL_A"], S["CAL_B"], S["CAL_D1"], S["CAL_D2"]
    assert d1.academic_year == d2.academic_year and d1.id != d2.id and ca.academic_year != cb.academic_year
    # two different batches (calendars) with the same starting year share ONE (year, code) sequence
    _, r1, _ = await _select_ok(_n(), ca.academic_year, S["CA"], S["P1"].id, calendar_id=ca.id)
    _, r2, _ = await _select_ok(_n(), cb.academic_year, S["CB"], S["P1"].id, calendar_id=cb.id)
    assert (r1, r2) == (f"2047-{CODE_A}-001", f"2047-{CODE_A}-002"), (r1, r2)
    # calendars with an identical label are told apart by id; both store their own id
    c1 = await _new_candidate(_n(), d1.academic_year, S["CA"], S["P1"].id, calendar_id=d1.id)
    c2 = await _new_candidate(_n(), d2.academic_year, S["CA"], S["P1"].id, calendar_id=d2.id)
    assert (await _cand_row(c1))[0].academic_calendar_id == d1.id and (await _cand_row(c2))[0].academic_calendar_id == d2.id
    assert (await _select(c1)).status_code == 200 and (await _select(c2)).status_code == 200
    rolls = sorted([(await _cand_row(c1))[1], (await _cand_row(c2))[1]])
    assert rolls == [f"2048-{CODE_A}-001", f"2048-{CODE_A}-002"], rolls
    async with AsyncSessionLocal() as db:
        keys = (await db.execute(select(RollNumberSequence.year, RollNumberSequence.code).where(RollNumberSequence.code == CODE_A, RollNumberSequence.year.in_((2047, 2048))))).all()
    assert sorted(keys) == [(2047, CODE_A), (2048, CODE_A)], "one row per (year, code) — the calendar is not part of the key"
    # legacy candidate (no calendar) keeps a NULL reference
    cl = await _new_candidate(_n(), "2049-50", S["CA"], S["P1"].id)
    assert (await _cand_row(cl))[0].academic_calendar_id is None


async def t_manual_edit_via_auth_users_paths():
    # PATCH /auth/users/{id} refuses student accounts outright (they are managed under Students),
    # so it is not a student-roll path.
    _, roll, uid = await _select_ok(_n(), "2044-45", S["CA"], S["P1"].id)
    r = await _call("PATCH", f"/auth/users/{uid}", TOK["sa"], json={"student_roll": f"2044-{CODE_A}-090"})
    assert r.status_code == 400 and "managed under Students" in r.json()["detail"], r.text
    async with AsyncSessionLocal() as db:
        assert (await db.get(User, uid)).student_roll == roll, "the refused request must not change the roll"
    # POST /auth/users with a roll — audited, duplicate rejected, counter respected
    body = {"email": f"{_PFX}mk_{_TAG}@avfu.ac.in", "password": "ZzTest#12345", "first_name": "ZZTEST", "last_name": "Mk",
            "role": "student", "student_roll": f"2044-{CODE_A}-200"}
    r = await _call("POST", "/auth/users", TOK["sa"], json=body)
    assert r.status_code == 201, r.text
    new_uid = r.json()["id"]
    rows = await _audit_rows(new_uid)
    assert len(rows) == 1 and rows[0].old_value == {"student_roll": None}
    dup = await _call("POST", "/auth/users", TOK["sa"], json={**body, "email": f"{_PFX}mk2_{_TAG}@avfu.ac.in"})
    assert dup.status_code == 409, dup.text
    bad = await _call("POST", "/auth/users", TOK["sa"], json={**body, "email": f"{_PFX}mk3_{_TAG}@avfu.ac.in", "student_roll": f"2044-{CODE_A}-0200"})
    assert bad.status_code == 422, bad.text
    _, nxt2, _ = await _select_ok(_n(), "2044-45", S["CA"], S["P1"].id)
    assert nxt2 == f"2044-{CODE_A}-201", nxt2


async def t_concurrent_selections_endpoint():
    label, k = "2046-47", 8
    cids = [await _new_candidate(_n(), label, S["CA"] if i % 2 else S["CB"], S["P1"].id) for i in range(k)]   # CA and CB share CODE_A
    for cid in cids:
        assert (await _call("PATCH", f"/orientation/candidates/{cid}/attendance", TOK["sa"], params={"status": "present"})).status_code == 200
    rs = await asyncio.gather(*[_call("PATCH", f"/orientation/candidates/{cid}/selection", TOK["sa"], params={"status": "selected"}) for cid in cids])
    assert all(r.status_code == 200 for r in rs), [r.text for r in rs if r.status_code != 200]
    rolls = sorted([(await _cand_row(cid))[1] for cid in cids])
    assert rolls == [f"2046-{CODE_A}-{i:03d}" for i in range(1, k + 1)], rolls



async def _user_exists(email) -> bool:
    async with AsyncSessionLocal() as db:
        return (await db.execute(select(User.id).where(User.email == email))).scalar_one_or_none() is not None


def _post_body(tag, roll):
    return {"email": f"{_PFX}pu_{tag}_{_TAG}@avfu.ac.in", "password": "ZzTest#12345", "first_name": "ZZTEST", "last_name": f"Pu{tag}",
            "role": "student", "student_roll": roll}


async def t_post_auth_users_roll_rules():
    code = f"ZZ{_U}P"
    # valid canonical roll for a brand-new (year, code): created, audited, counter initialised
    r = await _call("POST", "/auth/users", TOK["sa"], json=_post_body("ok", f"2053-{code}-120"))
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    rows = await _audit_rows(uid)
    assert len(rows) == 1 and rows[0].new_value == {"student_roll": f"2053-{code}-120"} and rows[0].metadata_["source"] == "POST /auth/users"
    async with AsyncSessionLocal() as db:
        assert (await db.execute(select(RollNumberSequence.last_value).where(RollNumberSequence.year == 2053, RollNumberSequence.code == code))).scalar_one() == 120, \
            "the (year, code) counter was initialised at the assigned number"
    # the generator can never issue it: the next allocation continues after 120
    assert await _alloc(2053, code) == 121
    # invalid formats: nothing is created
    for i, bad in enumerate((f"ZZTEST-LEGACY-{_TAG}", f"2053-{code}-7", f"2053-{code}-07", f"2053-{code.lower()}-130", f"2053-{code}-000",
                              f"2053-{code}-0130", "53-X-001", f" 2053-{code}-130", f"2053-{code}-13a", f"2053-{code}-130 ")):
        r = await _call("POST", "/auth/users", TOK["sa"], json=_post_body(f"bad{i}", bad))
        assert r.status_code == 422, (bad, r.status_code, r.text)
        assert not await _user_exists(f"{_PFX}pu_bad{i}_{_TAG}@avfu.ac.in"), f"{bad!r} must not create a user"
    # exact duplicate; numerically equivalent duplicate of a legacy (unpadded) roll
    r = await _call("POST", "/auth/users", TOK["sa"], json=_post_body("dup", f"2053-{code}-120"))
    assert r.status_code == 409 and not await _user_exists(f"{_PFX}pu_dup_{_TAG}@avfu.ac.in"), r.text
    await _with_rolls(f"2053-{code}-7")
    r = await _call("POST", "/auth/users", TOK["sa"], json=_post_body("eq", f"2053-{code}-007"))
    assert r.status_code == 409 and not await _user_exists(f"{_PFX}pu_eq_{_TAG}@avfu.ac.in"), "007 equals the existing -7"
    # unrelated creation behaviour is preserved: no roll supplied -> still created; authorisation unchanged
    body = _post_body("noroll", None)
    del body["student_roll"]
    assert (await _call("POST", "/auth/users", TOK["sa"], json=body)).status_code == 201
    assert (await _call("POST", "/auth/users", TOK["faculty"], json=_post_body("forbidden", f"2053-{code}-200"))).status_code == 403
    assert not await _user_exists(f"{_PFX}pu_forbidden_{_TAG}@avfu.ac.in")


async def t_post_assigned_roll_is_respected_by_selection():
    label = "2054-55"
    r = await _call("POST", "/auth/users", TOK["sa"], json=_post_body("sel", f"2054-{CODE_A}-040"))
    assert r.status_code == 201, r.text
    _, roll, _ = await _select_ok(_n(), label, S["CA"], S["P1"].id)
    assert roll == f"2054-{CODE_A}-041", roll


# ── concurrency (real PostgreSQL, real transactions) ────────────────────────

async def _gather_status(*coros):
    return sorted(r.status_code for r in await asyncio.gather(*coros))


async def t_concurrent_patch_same_roll_one_winner():
    _, ra, a = await _select_ok(_n(), "2055-56", S["CA"], S["P1"].id)
    cid_b, rb, b = await _select_ok(_n(), "2055-56", S["CA"], S["P1"].id)
    target = f"2055-{CODE_A}-077"
    body = {"student_roll": target, "student_roll_reason": "concurrent correction test"}
    for _ in range(3):      # repeated to shake out ordering luck
        codes = await _gather_status(_call("PATCH", f"/students/{a}", TOK["sa"], json=body), _call("PATCH", f"/students/{b}", TOK["sa"], json=body))
        if codes == [200, 409]:
            break
        # a previous round's winner already holds it: restore both and retry
        async with AsyncSessionLocal() as db:
            await db.execute(text("update ams_users set student_roll = :r where id = :i"), {"r": ra, "i": a})
            await db.commit()
    assert codes == [200, 409], f"exactly one of two concurrent identical corrections may win, got {codes}"
    async with AsyncSessionLocal() as db:
        holders = (await db.execute(select(User.id).where(User.student_roll == target))).scalars().all()
    assert len(holders) == 1, holders
    loser = b if holders[0] == a else a
    assert len(await _audit_rows(loser)) == 0, "the rejected request left no audit entry"
    assert (await _cand_row(cid_b))[0].roll_no == ((await _cand_row(cid_b))[1]), "candidate/student rolls stay synchronised"


async def t_concurrent_post_same_roll_one_winner():
    code = f"ZZ{_U}M"
    r1, r2 = await asyncio.gather(_call("POST", "/auth/users", TOK["sa"], json=_post_body("m1", f"2056-{code}-050")),
                                  _call("POST", "/auth/users", TOK["sa"], json=_post_body("m2", f"2056-{code}-050")))
    assert sorted([r1.status_code, r2.status_code]) == [201, 409], (r1.status_code, r2.text, r2.status_code, r2.text)
    async with AsyncSessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(User).where(User.student_roll == f"2056-{code}-050"))).scalar_one() == 1


async def t_concurrent_patch_vs_post_one_winner():
    code = f"ZZ{_U}N"
    _, ra, a = await _select_ok(_n(), "2057-58", S["CA"], S["P1"].id)
    codes = await _gather_status(
        _call("PATCH", f"/students/{a}", TOK["sa"], json={"student_roll": f"2057-{code}-050", "student_roll_reason": "concurrent patch vs post"}),
        _call("POST", "/auth/users", TOK["sa"], json=_post_body("n1", f"2057-{code}-050")))
    assert codes in ([200, 409], [201, 409]), codes
    async with AsyncSessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(User).where(User.student_roll == f"2057-{code}-050"))).scalar_one() == 1


async def _hold_insert(roll, email, started, hold_seconds):
    """A transaction that has inserted a student with `roll` but not yet committed."""
    async with AsyncSessionLocal() as db:
        db.add(User(email=email, first_name="ZZTEST", last_name="Hold", role=UserRole.STUDENT, student_roll=roll, is_active=True, is_verified=True))
        await db.flush()
        started.set()
        await asyncio.sleep(hold_seconds)
        await db.commit()


async def t_database_blocks_numerically_equivalent_rolls():
    """Bypasses the API entirely: the DB index alone must stop `-7` and `-007` (and the reverse)."""
    code = f"ZZ{_U}E"
    for first, second in ((f"2058-{code}-7", f"2058-{code}-007"), (f"2059-{code}-007", f"2059-{code}-7"), (f"2060-{code}-0009", f"2060-{code}-9")):
        started = asyncio.Event()
        holder = asyncio.create_task(_hold_insert(first, f"{_PFX}eq1_{abs(hash(first)) % 10**8}_{_TAG}@avfu.ac.in", started, 1.2))
        await started.wait()
        async with AsyncSessionLocal() as db:
            db.add(User(email=f"{_PFX}eq2_{abs(hash(second)) % 10**8}_{_TAG}@avfu.ac.in", first_name="ZZTEST", last_name="Second", role=UserRole.STUDENT,
                        student_roll=second, is_active=True, is_verified=True))
            try:
                await db.flush()          # blocks until the holder commits, then violates the unique index
                await db.commit()
                outcome = "inserted"
            except IntegrityError:
                await db.rollback()
                outcome = "blocked"
        await holder
        assert outcome == "blocked", f"{first} and {second} must not both be stored"
    # rolls of different numbers / other shapes are unaffected by the guard
    await _with_rolls(f"2061-{code}-8", f"2061-{code}-9", f"2061-{code}-X-9", f"2061-LEGACY(II)-{code}")


async def t_patch_racing_an_uncommitted_equivalent_roll_is_a_clean_409():
    """The application check cannot see an uncommitted concurrent insert of `-7`; the DB index must reject the
    PATCH to `-007`, and the endpoint must answer 409 (not 500) with nothing half-applied."""
    code = f"ZZ{_U}F"
    cid, roll_before, uid = await _select_ok(_n(), "2062-63", S["CA"], S["P1"].id)
    started = asyncio.Event()
    holder = asyncio.create_task(_hold_insert(f"2062-{code}-7", f"{_PFX}hold_{_TAG}@avfu.ac.in", started, 1.5))
    await started.wait()
    r = await _call("PATCH", f"/students/{uid}", TOK["sa"], json={"student_roll": f"2062-{code}-007", "student_roll_reason": "race with uncommitted equivalent"})
    await holder
    assert r.status_code == 409, (r.status_code, r.text)
    c, roll_now, _ = await _cand_row(cid)
    assert roll_now == roll_before and c.roll_no == roll_before, "nothing half-applied"
    assert len(await _audit_rows(uid)) == 0, "no audit entry for the failed correction"
    async with AsyncSessionLocal() as db:
        assert (await db.execute(select(func.count()).select_from(RollNumberSequence).where(RollNumberSequence.code == code))).scalar_one() == 0, "no counter was advanced"


async def t_deactivated_config_leaves_existing_students_valid():
    async with AsyncSessionLocal() as db:
        before = (await db.execute(select(func.count()).select_from(User).where(User.student_roll.like(f"20%-{CODE_A}-%")))).scalar_one()
    for cfg in (S["CFG_A"], S["CFG_B"]):
        assert (await _call("PUT", f"/admin/roll-number-configs/{cfg}", TOK["sa"], json={"is_active": False})).status_code == 200
    async with AsyncSessionLocal() as db:
        after = (await db.execute(select(func.count()).select_from(User).where(User.student_roll.like(f"20%-{CODE_A}-%")))).scalar_one()
    assert before == after and before > 0
    cid = await _new_candidate(_n(), "2045-46", S["CA"], S["P1"].id)
    assert (await _select(cid)).status_code == 409


# ── setup / teardown / runner ───────────────────────────────────────────────

async def _setup():
    async with AsyncSessionLocal() as db:
        holders = (await db.execute(text("select count(*) from ams_user_role_assignments where role::text like 'INCHARGE_ACADEMIC_CELL%' or role::text='DPGS'"))).scalar_one()
        stray = (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{_PFX}%")))).scalar_one()
        if stray:
            print("STOP: stray zztest_rnc_ users exist from a previous failed run."); sys.exit(2)
        p1 = (await db.execute(select(Program).where(Program.code == "MVSc"))).scalar_one()
        p2 = (await db.execute(select(Program).where(Program.id != p1.id, Program.is_active.is_(True),
                                                     Program.id.in_(select(ProgramDepartment.program_id))).limit(1))).scalars().first()
        assert p2 is not None, "test requires a second Programme with a Department association in the local dev DB"
        S["P1"], S["P2"] = p1, p2
        S["D1"] = (await db.execute(select(Department).join(ProgramDepartment, ProgramDepartment.department_id == Department.id)
                                    .where(ProgramDepartment.program_id == p1.id).limit(1))).scalars().first()
        # the candidate's department must also satisfy P2 when P2 candidates are created
        S["D2"] = (await db.execute(select(Department).join(ProgramDepartment, ProgramDepartment.department_id == Department.id)
                                    .where(ProgramDepartment.program_id == p2.id).limit(1))).scalars().first()
        admin_id = (await db.execute(select(User.id).where(User.role == UserRole.SUPER_ADMIN).limit(1))).scalar_one()
        S["ADMIN"] = admin_id
        for key, code in (("CA", f"ZZRA{_U}"), ("CB", f"ZZRB{_U}"), ("CC", f"ZZRC{_U}")):
            col = College(name=f"{_LABEL} {key}", code=code)
            db.add(col)
            await db.flush()
            S[key] = col.id
        db.add(CollegeProgram(college_id=S["CA"], program_id=p1.id))
        db.add(CollegeProgram(college_id=S["CB"], program_id=p1.id))
        db.add(CollegeProgram(college_id=S["CB"], program_id=p2.id))
        cal = AcademicCalendar(name=f"{_LABEL} cal", academic_year="2040-41 ZZ", start_date=date(2099, 6, 1), end_date=date(2100, 5, 31),
                               status="draft", created_by=admin_id)
        db.add(cal)
        extra = {}
        for key, name, label in (("CAL_A", "A", "2047-48 ZZ"), ("CAL_B", "B", "2047-49 ZZ P2"),
                                 ("CAL_D1", "D1", "2048-49 ZZ"), ("CAL_D2", "D2", "2048-49 ZZ")):
            extra[key] = AcademicCalendar(name=f"{_LABEL} cal {name}", academic_year=label, start_date=date(2098, 6, 1),
                                          end_date=date(2099, 5, 31), status="draft" if key != "CAL_D2" else "active", created_by=admin_id)
            db.add(extra[key])
        await db.commit()
        await db.refresh(cal)
        for key, obj in extra.items():
            await db.refresh(obj)
            S[key] = obj
        S["CAL"] = cal
    TOK["sa"] = await _session(admin_id)
    await _mk_user("faculty", UserRole.FACULTY, S["D1"])
    await _mk_user("hod", UserRole.HOD, S["D1"])
    await _mk_user("student", UserRole.STUDENT)


async def _teardown():
    async with AsyncSessionLocal() as db:
        uids = [r for r in (await db.execute(select(User.id).where(User.email.like(f"{_PFX}%")))).scalars().all()]
        await db.execute(delete(AuditLog).where(AuditLog.entity_id.in_([str(u) for u in uids] or ["-"]), AuditLog.action == "student_roll_manual_change"))
        await db.execute(delete(OrientationCandidate).where(OrientationCandidate.personal_email.like(f"{_PFX}%")))
        await db.execute(delete(RollNumberConfig).where(RollNumberConfig.college_id.in_(select(College.id).where(College.name.like(f"{_LABEL}%")))))
        await db.execute(delete(RollNumberSequence).where(RollNumberSequence.code.like(f"ZZ{_U}%")))
        await db.execute(delete(RefreshToken).where(RefreshToken.device_info == _DEVICE))
        await db.execute(delete(UserRoleAssignment).where(UserRoleAssignment.user_id.in_(uids or [uuid.uuid4()])))
        await db.execute(delete(User).where(User.email.like(f"{_PFX}%")))
        await db.execute(delete(CollegeProgram).where(CollegeProgram.college_id.in_(select(College.id).where(College.name.like(f"{_LABEL}%")))))
        await db.execute(delete(College).where(College.name.like(f"{_LABEL}%")))
        await db.execute(delete(AcademicCalendar).where(AcademicCalendar.name.like(f"{_LABEL} cal%")))
        await db.commit()


async def _run(name, fn):
    try:
        await fn()
        record(name, True)
    except Exception as e:  # noqa: BLE001
        record(name, False, f"{type(e).__name__}: {e}")


async def main():
    orig_email = orientation_module.send_email
    orientation_module.send_email = lambda to, subject, body: True
    try:
        await _setup()
        cases = {
            "CFG: Super Admin can create (code upper-cased), update, activate and deactivate": t_config_crud_and_activation,
            "CFG: faculty / HOD / student / anonymous cannot manage configurations (403)": t_unauthorised_roles_cannot_manage,
            "CFG: duplicate active College+Programme rejected (API + DB index); reactivation guarded": t_duplicate_active_pair_rejected_and_reactivation_guard,
            "CFG: two College+Programme pairs may share one code": t_shared_code_allowed,
            "CFG: invalid College-Programme pair, bad codes, unknown college rejected": t_invalid_pair_and_code_rejected,
            "CFG: configurations cannot be hard-deleted (no DELETE route)": t_no_hard_delete,
            "GEN: year = first four-digit year in the label (and bad labels rejected)": t_year_extraction,
            "GEN: min 3-digit padding, grows past 999 with no hard limit": t_padding_and_expansion,
            "GEN: lazy init from existing rolls (-7 & -044 -> 045); legacy/look-alike shapes ignored": t_lazy_initialisation_and_legacy_shapes,
            "GEN: a new year / a different code starts a new sequence": t_new_year_resets_sequence,
            "GEN: 12 concurrent allocations -> 001..012, no duplicates": t_concurrent_allocation_no_duplicates,
            "SELECT: configured code + padding, shared counter across configs, new year resets, has_issued set": t_selection_generates_configured_roll_and_shares_counter,
            "SELECT: missing configuration -> 409, candidate stays pending, nothing created": t_missing_config_blocks_selection_without_partial_state,
            "SELECT: inactive configuration blocks selection": t_inactive_config_blocks_selection,
            "SELECT: missing/invalid Academic Year -> 422, nothing created": t_missing_or_invalid_year_blocks_selection,
            "SELECT: calendar id stored/validated; year comes from the label; legacy (no calendar) still works": t_calendar_reference_stored_and_validated,
            "PROTECT: code is immutable once rolls are issued; deactivate/reactivate OK; new code = new config; counts accurate": t_config_changes_never_touch_existing_rolls,
            "PROTECT: candidate editing never regenerates a roll": t_candidate_edit_does_not_regenerate_roll,
            "MANUAL: PATCH /students audited + synced + unique (-50/-0050 equal) + generator respects it": t_manual_edit_audited_synced_and_unique,
            "MANUAL: PATCH/POST /auth/users roll paths audited, unique, counter respected": t_manual_edit_via_auth_users_paths,
            "MANUAL: Super Admin legacy roll correction — canonical format, reason, audit, counter advanced, other roles 403": t_legacy_roll_correction_by_super_admin,
            "SEQUENCE: different batches (calendars) share one (year, code) sequence; duplicate-label calendars keep their own ids": t_batches_share_one_sequence_and_duplicate_labels_keep_ids,
            "SELECT: 8 simultaneous selections through the API (two colleges sharing a code) -> 001..008, no duplicates": t_concurrent_selections_endpoint,
            "POST /auth/users: canonical roll, invalid/duplicate/equivalent rejected, counter initialised, unrelated behaviour kept": t_post_auth_users_roll_rules,
            "POST /auth/users: a manually assigned roll is respected by the next selection": t_post_assigned_roll_is_respected_by_selection,
            "CONCURRENT: two PATCH /students to the same roll -> exactly one 200 and one 409": t_concurrent_patch_same_roll_one_winner,
            "CONCURRENT: two POST /auth/users with the same roll -> one 201 and one 409": t_concurrent_post_same_roll_one_winner,
            "CONCURRENT: PATCH vs POST for the same roll -> exactly one winner": t_concurrent_patch_vs_post_one_winner,
            "DATABASE: -7 / -007 (both orders, padded variants) cannot both be stored, even bypassing the API": t_database_blocks_numerically_equivalent_rolls,
            "CONCURRENT: PATCH racing an uncommitted equivalent roll -> clean 409, nothing half-applied": t_patch_racing_an_uncommitted_equivalent_roll_is_a_clean_409,
            "PROTECT: deactivating configs leaves existing students intact; new selection then blocked": t_deactivated_config_leaves_existing_students_valid,
        }
        for name, fn in cases.items():
            await _run(name, fn)
    finally:
        orientation_module.send_email = orig_email
        await _teardown()
        async with AsyncSessionLocal() as db:
            left = {
                "users": (await db.execute(select(func.count()).select_from(User).where(User.email.like(f"{_PFX}%")))).scalar_one(),
                "candidates": (await db.execute(select(func.count()).select_from(OrientationCandidate).where(OrientationCandidate.personal_email.like(f"{_PFX}%")))).scalar_one(),
                "configs": (await db.execute(select(func.count()).select_from(RollNumberConfig).where(RollNumberConfig.code.like(f"ZZ%")))).scalar_one(),
                "sequences": (await db.execute(select(func.count()).select_from(RollNumberSequence).where(RollNumberSequence.code.like(f"ZZ{_U}%")))).scalar_one(),
                "colleges": (await db.execute(select(func.count()).select_from(College).where(College.name.like(f"{_LABEL}%")))).scalar_one(),
                "calendars": (await db.execute(select(func.count()).select_from(AcademicCalendar).where(AcademicCalendar.name.like(f"{_LABEL} cal%")))).scalar_one(),
                "sessions": (await db.execute(select(func.count()).select_from(RefreshToken).where(RefreshToken.device_info == _DEVICE))).scalar_one(),
            }
        record("cleanup: no ZZTEST_RNC row remains", not any(left.values()), str(left))
    print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
    if FAILED:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
