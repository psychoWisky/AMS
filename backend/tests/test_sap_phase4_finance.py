"""SAP Phase 4 - the Finance & Accounts role: exactly one holder (application AND database), exclusivity, role replacement, portal / token / AMS
isolation and the Finance authorization boundary.

Runs on a DISPOSABLE loopback database (tests/sap_harness.py; the clone is brought to the migration head by Alembic - the development database
is only its template). Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_phase4_finance"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import asyncio
import hashlib
import uuid

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.security import create_access_token
from app.models.user import RefreshToken, UserRole

_SUP: list = [None]


async def db_error(stmt: str, contains: str = "", **params) -> str:
    try:
        async with H.AsyncSessionLocal() as db:
            await db.execute(H.text(stmt), params)
            await db.commit()
    except (IntegrityError, DBAPIError) as e:
        msg = str(e.orig if hasattr(e, "orig") else e)
        assert contains in msg, (contains, msg[:300])
        return msg
    raise AssertionError(f"database accepted: {stmt}")


async def sup() -> str:
    if _SUP[0]:
        return _SUP[0]
    uid = await H.mk_user("sup4", UserRole.SUPER_ADMIN)
    rt = uuid.uuid4()
    async with H.AsyncSessionLocal() as db:
        db.add(RefreshToken(id=rt, user_id=uid, token_hash=hashlib.sha256(str(rt).encode()).hexdigest(), device_info="ZZTEST-sp2"))
        await db.commit()
    _SUP[0] = create_access_token(str(uid), {"sid": str(rt)})
    return _SUP[0]


async def replace(uid, from_role: str, to_role: str):
    return await H.call("POST", f"/auth/users/{uid}/roles/replace", await sup(), json={"from_role": from_role, "to_role": to_role})


async def holders() -> int:
    return await H.scalar("select count(*) from ams_user_role_assignments where role::text = 'SAP_FINANCE'")


async def clear_finance() -> None:
    """Convert the current Finance account back to a student (the sanctioned replace-role operation), so the next test starts without a holder."""
    for (uid,) in (await H.sql("select user_id from ams_user_role_assignments where role::text = 'SAP_FINANCE'")).all():
        assert (await replace(uid, "sap_finance", "student")).status_code == 200
        await H.sql("update ams_users set email = email || '.old' where id = :u", u=uid)     # frees the address for the next Finance test account
    H.TOKENS.pop("finance:fin1", None)
    H.U.pop("fin1", None)


# ── single holder ───────────────────────────────────────────────────────────────────────────────────────────────────────

async def t_exactly_one_user_can_hold_the_finance_role_in_the_application_and_the_database():
    await clear_finance()
    a = await H.mk_user("fa1", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    b = await H.mk_user("fb1", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    r = await replace(a, "student", "sap_finance")
    assert r.status_code == 200, r.text
    assert await holders() == 1
    r = await replace(b, "student", "sap_finance")
    assert r.status_code == 409 and "already assigned" in r.text, r.text
    # the database refuses it independently of the application: a direct second assignment violates the single-holder index
    await db_error("insert into ams_user_role_assignments (id, user_id, role, department_id, assigned_at) values (gen_random_uuid(), :u, 'SAP_FINANCE', null, now())",
                   "uq_user_role_assignment_single_holder", u=b)
    assert await holders() == 1
    # ... and a legacy-role write cannot sneak a second Finance user in either (exclusivity: legacy role and assignments must agree)
    await db_error("update ams_users set role = 'SAP_FINANCE' where id = :u", "SAP_FINANCE is exclusive", u=b)


async def t_concurrent_role_assignment_has_exactly_one_winner():
    await clear_finance()
    ids = [await H.mk_user(f"fc{i}", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"]) for i in range(6)]
    rs = await asyncio.gather(*[replace(u, "student", "sap_finance") for u in ids])
    codes = sorted(r.status_code for r in rs)
    assert codes == [200] + [409] * 5, (codes, [r.text[:120] for r in rs])
    assert await holders() == 1


async def t_the_role_is_exclusive_in_both_directions_in_the_application_and_the_database():
    await clear_finance()
    f = await H.mk_user("fe1", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    other = await H.mk_user("fe2", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    assert (await replace(f, "student", "sap_finance")).status_code == 200
    # nobody can add another role to the Finance account ...
    r = await H.call("POST", f"/auth/users/{f}/roles", await sup(), json={"role": "student"})
    assert r.status_code == 409 and "exclusive" in r.text.lower(), r.text
    await db_error("insert into ams_user_role_assignments (id, user_id, role, department_id, assigned_at) values (gen_random_uuid(), :u, 'STUDENT', null, now())", "SAP_FINANCE is exclusive", u=f)
    # ... and the Finance role cannot be layered onto an account that holds another role
    r = await H.call("POST", f"/auth/users/{other}/roles", await sup(), json={"role": "sap_finance"})
    assert r.status_code == 409, r.text
    # SAP administrator and Finance are mutually exclusive too
    await clear_finance()                                                   # (no holder, so it is the exclusivity trigger - not the single-holder index - that answers)
    adm2 = await H.mk_user("fe3", UserRole.SAP_ADMIN)
    await db_error("insert into ams_user_role_assignments (id, user_id, role, department_id, assigned_at) values (gen_random_uuid(), :u, 'SAP_FINANCE', null, now())", "SAP_ADMIN is exclusive", u=adm2)


async def t_replace_role_converts_into_and_out_of_finance_and_revokes_sessions():
    await clear_finance()
    u = await H.mk_user("fr1", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    assert (await replace(u, "student", "sap_finance")).status_code == 200
    tok = await H.login("fr1", "finance")
    assert (await H.call("GET", "/sap/finance/overview", tok)).status_code == 200
    r = await replace(u, "sap_finance", "student")
    assert r.status_code == 200 and await holders() == 0, r.text
    assert (await H.call("GET", "/sap/finance/overview", tok)).status_code in (401, 403), "the Finance session died with the role"
    # replace-role handles transitions into or out of exactly ONE exclusive role: administrator <-> finance directly is refused
    adm = await H.mk_user("fr2", UserRole.SAP_ADMIN)
    r = await replace(adm, "sap_admin", "sap_finance")
    assert r.status_code == 400, r.text
    # only a Super Admin may do any of this
    r = await H.call("POST", f"/auth/users/{u}/roles/replace", await H.admin_token(), json={"from_role": "student", "to_role": "sap_finance"})
    assert r.status_code in (401, 403), "a SAP session is not an AMS Super Admin"


# ── portal / token / AMS isolation ─────────────────────────────────────────────────────────────────────────────────────

async def t_finance_login_session_pinning_and_cross_portal_refusals():
    await clear_finance()
    f = await H.mk_user("fp1", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    assert (await replace(f, "student", "sap_finance")).status_code == 200
    adm = await H.admin_token()
    stu_id = await H.mk_user("fp2", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    stu = await H.student_token("fp2")
    fin = await H.login("fp1", "finance")
    me = (await H.call("GET", "/sap/auth/me", fin)).json()
    assert me["portal"] == "finance" and "student_roll" not in me, me
    # credentials only work on the portal of the account's own role
    for portal in ("admin", "student"):
        r = await H.call("POST", f"/sap/auth/{portal}/login", None, json={"email": H.email("fp1"), "password": H.PW})
        assert r.status_code == 401, (portal, r.status_code)
    r = await H.call("POST", "/sap/auth/finance/login", None, json={"email": H.email("fp2"), "password": H.PW})
    assert r.status_code == 401, "a student cannot sign in to the Finance portal"
    r = await H.call("POST", "/sap/auth/finance/login", None, json={"email": H.email("adm1"), "password": H.PW})
    assert r.status_code == 401, "nor can a SAP administrator"
    # the AMS refuses the account entirely
    r = await H.call("POST", "/auth/login", None, json={"email": H.email("fp1"), "password": H.PW})
    assert r.status_code == 403 and "Finance" in r.text, r.text
    assert await H.scalar("select count(*) from ams_refresh_tokens where user_id = :u and scope is null", u=f) == 0, "no AMS session was created"
    assert (await H.call("GET", "/auth/me", fin)).status_code == 403, "a Finance token is never an AMS credential"
    # tokens are refused across portals in every direction
    for tok, name in ((adm, "admin"), (stu, "student")):
        assert (await H.call("GET", "/sap/finance/overview", tok)).status_code == 403, f"{name} token on a Finance route"
    assert (await H.call("GET", "/sap/admin/payments", fin)).status_code == 403
    assert (await H.call("GET", "/sap/student/payments", fin)).status_code == 403
    assert (await H.call("GET", "/sap/finance/overview", None)).status_code in (401, 403)
    assert (await H.call("GET", "/sap/finance/overview", await sup())).status_code == 403, "an AMS Super Admin token is not a Finance session"
    # refresh keeps the portal
    r = await H.call("POST", "/sap/auth/finance/login", None, json={"email": H.email("fp1"), "password": H.PW})
    rr = await H.call("POST", "/sap/auth/refresh", None, json={"refresh_token": r.json()["refresh_token"]})
    assert rr.status_code == 200 and rr.json()["portal"] == "finance", rr.text
    # removing the role kills the very next request
    await H.sql("delete from ams_user_role_assignments where user_id = :u", u=f)
    assert (await H.call("GET", "/sap/finance/overview", fin)).status_code == 401


async def t_finance_cannot_reach_administration_clearance_or_confirmation_functions():
    await clear_finance()
    sc = await H.scenario("fz1")
    await H.to_payable(sc)
    fin = await H.finance_token()
    pid = await H.scalar("select 1")                                   # (any uuid will do: the role check precedes the lookup)
    zero = "00000000-0000-0000-0000-000000000001"
    forbidden = [
        ("GET", "/sap/admin/payments"), ("GET", "/sap/admin/admissions"), ("GET", f"/sap/admin/admissions/{sc['admission']}"), ("GET", "/sap/admin/windows"),
        ("GET", "/sap/admin/fee-structures"), ("GET", "/sap/admin/clearance/cases"), ("GET", "/sap/admin/students"), ("GET", "/sap/admin/batches"),
        ("POST", f"/sap/admin/payments/{zero}/confirm"), ("POST", f"/sap/admin/payments/{zero}/offline-review"), ("POST", f"/sap/admin/payments/{zero}/resolve-review"),
        ("POST", f"/sap/admin/payments/{zero}/close"), ("POST", f"/sap/admin/payments/{zero}/refund-decision"), ("POST", f"/sap/admin/admissions/{sc['admission']}/reject"),
        ("POST", f"/sap/admin/admissions/{sc['admission']}/reopen"), ("POST", f"/sap/admin/admissions/{sc['admission']}/confirm"), ("POST", "/sap/admin/finance-requests"),
        ("POST", f"/sap/admin/refunds/{zero}/withdraw"), ("POST", "/sap/admin/reconciliation/run"), ("GET", "/sap/admin/payments-overview"),
        ("GET", f"/sap/admin/files/{zero}"), ("POST", f"/sap/student/obligations/{zero}/payments/online"), ("GET", "/sap/student/status"),
    ]
    for method, path in forbidden:
        r = await H.call(method, path, fin, **({"json": {}} if method == "POST" else {}))
        assert r.status_code == 403, (method, path, r.status_code, r.text[:120])
    # what Finance MAY see is limited to payments, refunds, requests and their receipts-to-be: the detail carries no evidence files or admission data
    p = await H.start_online(sc)
    assert p.status_code == 201
    d = (await H.call("GET", f"/sap/finance/payments/{p.json()['id']}", fin)).json()
    assert {"history", "verifications", "refunds", "finance_requests"} <= set(d), d.keys()
    assert "evidence" not in d and "clearance" not in d, "Finance sees no evidence files or clearance data"
    assert set(d["admission"]) == {"id", "status"}, "only the admission's id and status"
    # no route of the Finance API takes an amount of money
    schema = H.app.openapi()
    for path, ops in schema["paths"].items():
        if path.startswith("/api/v1/sap/finance/") or "refund" in path:
            for op in ops.values():
                body = (op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {}))
                ref = body.get("$ref", "").rsplit("/", 1)[-1]
                props = schema["components"]["schemas"].get(ref, {}).get("properties", {})
                assert "amount" not in props and "refund_amount" not in props, (path, props.keys())


async def t_a_finance_request_carries_the_context_needed_to_decide_and_no_files():
    from tests import test_sap_phase4 as P4
    await clear_finance()
    sc, pay = await P4.paid("fv1")
    await P4.reject(sc)
    rid = await H.finance_request(sc, "reopen_clearance", admission_id=sc["admission"])
    fin = await H.finance_token()
    lst = (await H.call("GET", "/sap/finance/requests", fin)).json()["items"]
    row = next(r for r in lst if r["id"] == rid)
    assert row["admission"]["programme"] and row["admission"]["batch"] and row["admission"]["target_term"], row["admission"]
    assert row["admission"]["clearance_status"] == "approved", "clearance STATUS (metadata) is shown"
    assert row["payment"]["student"]["roll"] is not None or row["payment"]["student"]["name"]
    d = (await H.call("GET", f"/sap/finance/requests/{rid}", fin)).json()
    assert d["request_remark"] and d["admission"]["rejection_remark"], "the SAP Admin's reason and the rejection remark"
    assert d["context"]["fee_lines"] and all({"code", "name", "amount"} == set(l) for l in d["context"]["fee_lines"]), "fee lines"
    assert {"history", "verifications", "gateway_attempts", "refunds", "finance_requests"} <= set(d["payment_detail"]), d["payment_detail"].keys()
    assert d["payment_detail"]["confirmation"] and d["payment_detail"]["history"], "payment history and confirmation"
    assert "reopenings" in d["context"] and "prior_requests" in d["context"]
    blob = H.json.dumps(d).lower() if hasattr(H, "json") else str(d).lower()
    for forbidden in ("file_id", "original_filename", "sha256", "evidence", "storage_path", "student_note"):
        assert forbidden not in blob, f"Finance must not receive {forbidden}"
    # the clearance FILES have no Finance route at all
    for path in (f"/sap/admin/clearance", "/sap/admin/files/00000000-0000-0000-0000-000000000001"):
        assert (await H.call("GET", path, fin)).status_code == 403, path


TESTS = [
    ("exactly one user can hold the role: application AND database (index, legacy-role trigger)", t_exactly_one_user_can_hold_the_finance_role_in_the_application_and_the_database),
    ("concurrent role assignment has exactly one winner", t_concurrent_role_assignment_has_exactly_one_winner),
    ("the role is exclusive in both directions (application and database)", t_the_role_is_exclusive_in_both_directions_in_the_application_and_the_database),
    ("replace-role converts into / out of Finance and revokes sessions; Super Admin only", t_replace_role_converts_into_and_out_of_finance_and_revokes_sessions),
    ("Finance login, session pinning, cross-portal and AMS refusals", t_finance_login_session_pinning_and_cross_portal_refusals),
    ("a Finance request carries the context needed to decide - and no files", t_a_finance_request_carries_the_context_needed_to_decide_and_no_files),
    ("Finance cannot reach administration, clearance or confirmation functions; no amount in any refund API", t_finance_cannot_reach_administration_clearance_or_confirmation_functions),
]

if __name__ == "__main__":
    entry("SAP Phase 4 - Finance & Accounts role", TESTS)
