"""SAP Phase 2, slice 1 — programme structures, programme-specific batches, student assignment, batch corrections, progression.

Real app + real PostgreSQL (local development DB) + real triggers (migration 0058). Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_foundations"""
from tests.sap_harness import *  # noqa: F401,F403  (sets SAP_PAYMENT_GATEWAY before the app is imported)
from tests import sap_harness as H
import asyncio
import uuid

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.sap.structures import validate_terms
from app.models.user import UserRole


async def db_error(stmt: str, contains: str = "", **params) -> str:
    """Run raw SQL that MUST be rejected by the database; returns the message."""
    try:
        async with H.AsyncSessionLocal() as db:
            await db.execute(H.text(stmt), params)
            await db.commit()
    except (IntegrityError, DBAPIError) as e:
        msg = str(e.orig if hasattr(e, "orig") else e)
        assert contains in msg, (contains, msg[:300])
        return msg
    raise AssertionError(f"database accepted: {stmt}")


def terms4():
    return [{"sequence_no": i + 1, "year_no": 1 + i // 2, "term_in_year": 1 + i % 2, "label": f"T{i + 1}", "is_final": i == 3} for i in range(4)]


async def t_term_validation_rules():
    ok = terms4()
    assert validate_terms(ok) == []
    assert validate_terms([]) and validate_terms([{**t, "sequence_no": t["sequence_no"] + 1} for t in ok])          # gap / not starting at 1
    assert validate_terms([{**t, "is_final": False} for t in ok])                                                      # no final
    assert validate_terms([{**t, "is_final": t["sequence_no"] == 2} for t in ok])                                      # final not last
    assert validate_terms([{**t, "is_final": True} for t in ok])                                                       # two finals
    bad_year = [dict(t) for t in ok]; bad_year[2]["year_no"] = 3
    assert validate_terms(bad_year), "a year may not be skipped"
    bad_slot = [dict(t) for t in ok]; bad_slot[1]["term_in_year"] = 3
    assert validate_terms(bad_slot), "term-in-year must be contiguous"
    blank = [dict(t) for t in ok]; blank[0]["label"] = "  "
    assert validate_terms(blank)
    zero = [dict(t) for t in ok]; zero[0]["duration_months"] = 0
    assert validate_terms(zero)


async def t_structure_api_validation_activation_and_immutability():
    a = await H.admin_token()
    r = await H.call("POST", "/sap/admin/programme-structures", a, json={"programme_id": str(H.W["prog_b"]), "name": "bad", "terms": [{**t, "is_final": False} for t in terms4()]})
    assert r.status_code == 422, r.text
    r = await H.call("POST", "/sap/admin/programme-structures", a, json={"programme_id": str(H.W["prog_b"]), "name": "B-struct", "terms": terms4(), "bogus": 1})
    assert r.status_code == 422, "unknown fields are rejected"
    r = await H.call("POST", "/sap/admin/programme-structures", a, json={"programme_id": str(H.W["prog_b"]), "name": "B-struct", "terms": terms4()})
    assert r.status_code == 201 and r.json()["status"] == "draft" and r.json()["version"] == 1, r.text
    sid = r.json()["id"]
    # a draft can be edited
    r = await H.call("PUT", f"/sap/admin/programme-structures/{sid}/terms", a, json={"terms": terms4()[:3] + [{**terms4()[3], "label": "Last"}]})
    assert r.status_code == 200
    assert (await H.call("POST", f"/sap/admin/programme-structures/{sid}/activate", a)).status_code == 200
    # an ACTIVE structure is immutable: API and database
    assert (await H.call("PUT", f"/sap/admin/programme-structures/{sid}/terms", a, json={"terms": terms4()})).status_code == 409
    term_id = (await H.call("GET", f"/sap/admin/programme-structures/{sid}", a)).json()["terms"][0]["id"]
    await db_error("update ams_sap_programme_terms set year_no = 5 where id = :t", "immutable", t=term_id)
    await db_error("delete from ams_sap_programme_terms where id = :t", "immutable", t=term_id)
    await db_error("insert into ams_sap_programme_terms (structure_id, sequence_no, year_no, term_in_year, label) values (:s, 9, 9, 9, 'x')", "immutable", s=sid)
    await db_error("update ams_sap_programme_structures set name = 'renamed' where id = :s", "immutable", s=sid)
    await db_error("delete from ams_sap_programme_structures where id = :s", "draft", s=sid)
    # a label alone may change
    r = await H.call("PATCH", f"/sap/admin/programme-terms/{term_id}", a, json={"label": "Renamed label"})
    assert r.status_code == 200 and r.json()["label"] == "Renamed label"
    # an active structure cannot return to draft
    await db_error("update ams_sap_programme_structures set status = 'draft' where id = :s", "invalid structure status", s=sid)


async def t_versioning_clone_and_activate_retires_previous():
    a = await H.admin_token()
    sid = H.W["structure"]
    r = await H.call("POST", f"/sap/admin/programme-structures/{sid}/clone", a)
    assert r.status_code == 201 and r.json()["version"] == 2 and r.json()["status"] == "draft", r.text
    v2 = r.json()["id"]
    # two ACTIVE versions of one family are impossible; activating v2 retires v1
    assert (await H.call("POST", f"/sap/admin/programme-structures/{v2}/activate", a)).status_code == 200
    s = {x["version"]: x["status"] for x in (await H.call("GET", f"/sap/admin/programme-structures?programme_id={H.W['prog']}", a)).json()}
    assert s == {1: "retired", 2: "active"}, s
    # restore: re-activate by cloning v1's content (v1 stays retired; students stay bound to it) — v3 then supersedes v2
    v1_students = (await H.call("GET", f"/sap/admin/programme-structures/{sid}", a)).json()["bound_students"]
    assert v1_students >= 0
    # keep the world's `structure` (v1) usable for scenarios: profile insertion requires an ACTIVE structure, so make a new active family
    r = await H.call("POST", "/sap/admin/programme-structures", a, json={"programme_id": str(H.W["prog"]), "name": "ZZTEST structure 2", "terms": terms4()})
    assert r.status_code == 201
    new = r.json()["id"]
    assert (await H.call("POST", f"/sap/admin/programme-structures/{new}/activate", a)).status_code == 200
    # a student can no longer be assigned to the RETIRED structure
    uid = await H.mk_user("fa_retired", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    cal = await H.new_calendar("fa1")
    b = (await H.call("POST", "/sap/admin/batches", a, json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(cal), "name": f"FA-{H.TAG}-1"})).json()["id"]
    first_term = (await H.call("GET", f"/sap/admin/programme-structures/{sid}", a)).json()["terms"][0]["id"]
    r = await H.call("POST", "/sap/admin/students/assignments/preview", a, json={"items": [{"student_id": str(uid)}], "batch_id": b, "structure_id": sid, "term_id": first_term})
    assert r.json()["error_count"] == 1 and "not active" in " ".join(r.json()["rows"][0]["errors"]), r.text
    # the world's structure was retired above — re-point the world at the new active one for later tests
    H.W["structure"] = new
    H.W["terms"] = [t["id"] for t in (await H.call("GET", f"/sap/admin/programme-structures/{new}", a)).json()["terms"]]


async def t_batches_are_programme_specific_and_unique():
    a = await H.admin_token()
    cal = await H.new_calendar("b1")
    body = {"programme_id": str(H.W["prog"]), "admission_calendar_id": str(cal), "name": f"B-{H.TAG}-1"}
    assert (await H.call("POST", "/sap/admin/batches", a, json=body)).status_code == 201
    assert (await H.call("POST", "/sap/admin/batches", a, json={**body, "name": f"B-{H.TAG}-2"})).status_code == 409, "one batch per programme and admission calendar"
    assert (await H.call("POST", "/sap/admin/batches", a, json={**body, "programme_id": str(H.W["prog_b"])})).status_code == 201, "another programme may have its own batch in the same year"
    bid = (await H.call("GET", f"/sap/admin/batches?programme_id={H.W['prog']}", a)).json()[0]["id"]
    await db_error("update ams_sap_batches set programme_id = :p where id = :b", "immutable", p=str(H.W["prog_b"]), b=bid)
    await db_error("delete from ams_sap_batches where id = :b", "cannot be deleted", b=bid)
    r = await H.call("POST", "/sap/admin/batches", a, json={"programme_id": str(uuid.uuid4()), "admission_calendar_id": str(cal), "name": "x"})
    assert r.status_code == 404


async def t_assignment_is_reviewed_validated_and_does_not_touch_ams_fields():
    a = await H.admin_token()
    cal = await H.new_calendar("as1")
    b = (await H.call("POST", "/sap/admin/batches", a, json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(cal), "name": f"AS-{H.TAG}"})).json()["id"]
    ok = await H.mk_user("as_ok", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    wrong = await H.mk_user("as_wrong", UserRole.STUDENT, program_id=H.W["prog_b"], college_id=H.W["college"])
    noprog = await H.mk_user("as_noprog", UserRole.STUDENT)
    staff = H.U["adm2"]
    before = await H.scalar("select admission_year::text || coalesce(academic_year_id::text,'') || program_id::text from ams_users where id = :u", u=str(ok)) or "none"
    body = {"items": [{"student_id": str(x)} for x in (ok, wrong, noprog, staff)], "batch_id": b, "structure_id": H.W["structure"], "term_id": H.W["terms"][0]}
    r = await H.call("POST", "/sap/admin/students/assignments/preview", a, json=body)
    rows = {x["student_id"]: x for x in r.json()["rows"]}
    assert rows[str(ok)]["ok"] and not rows[str(wrong)]["ok"] and not rows[str(noprog)]["ok"] and not rows[str(staff)]["ok"], r.text
    assert await H.scalar("select count(*) from ams_sap_student_profiles where student_id = :u", u=str(ok)) == 0, "preview writes nothing"
    r = await H.call("POST", "/sap/admin/students/assignments/confirm", a, json=body)
    assert r.json()["ok_count"] == 1 and r.json()["error_count"] == 3, r.text
    prof = await H.scalar("select batch_id::text from ams_sap_student_profiles where student_id = :u", u=str(ok))
    assert prof == b
    cur = await H.scalar("select cause from ams_sap_student_progression where student_id = :u and is_current", u=str(ok))
    assert cur == "admin_assign"
    r = await H.call("POST", "/sap/admin/students/assignments/confirm", a, json=body)
    assert r.json()["ok_count"] == 0, "an already-assigned student is refused"
    assert (await H.scalar("select admission_year::text || coalesce(academic_year_id::text,'') || program_id::text from ams_users where id = :u", u=str(ok)) or "none") == before, "AMS student fields untouched"
    # the profile guards (DB): programme must match the AMS programme at insert time, batch/structure are immutable
    other_batch = next(x["id"] for x in (await H.call("GET", f"/sap/admin/batches?programme_id={H.W['prog']}", a)).json() if x["id"] != b)
    await db_error("update ams_sap_student_profiles set batch_id = :b where student_id = :u", "approved correction", b=other_batch, u=str(ok))
    await db_error("delete from ams_sap_student_profiles where student_id = :u", "cannot be deleted", u=str(ok))


async def t_batch_correction_is_two_person():
    a1, a2 = await H.admin_token("adm1"), await H.admin_token("adm2")
    sc = await H.scenario("cor", open_window=False, eligible=False, with_fee=False)
    cal2 = await H.new_calendar("cor2")
    b2 = (await H.call("POST", "/sap/admin/batches", a1, json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(cal2), "name": f"COR2-{H.TAG}"})).json()["id"]
    uid = str(sc["uid"])
    assert (await H.call("POST", "/sap/admin/batch-corrections", a1, json={"student_id": uid, "to_batch_id": b2, "reason": "   "})).status_code == 422
    other_prog_batch = (await H.call("POST", "/sap/admin/batches", a1, json={"programme_id": str(H.W["prog_b"]), "admission_calendar_id": str(cal2), "name": f"COR3-{H.TAG}"})).json()["id"]
    assert (await H.call("POST", "/sap/admin/batch-corrections", a1, json={"student_id": uid, "to_batch_id": other_prog_batch, "reason": "x"})).status_code == 422
    assert (await H.call("POST", "/sap/admin/batch-corrections", a1, json={"student_id": uid, "to_batch_id": sc["batch"], "reason": "x"})).status_code == 422, "same batch"
    r = await H.call("POST", "/sap/admin/batch-corrections", a1, json={"student_id": uid, "to_batch_id": b2, "reason": "Admitted a year later"})
    assert r.status_code == 201 and r.json()["status"] == "pending", r.text
    cid = r.json()["id"]
    assert (await H.call("POST", "/sap/admin/batch-corrections", a2, json={"student_id": uid, "to_batch_id": b2, "reason": "dup"})).status_code == 409, "one pending correction per student"
    assert (await H.call("POST", f"/sap/admin/batch-corrections/{cid}/approve", a1, json={})).status_code == 403, "the requester cannot approve their own correction"
    assert await H.scalar("select batch_id::text from ams_sap_student_profiles where student_id = :u", u=uid) == sc["batch"], "still the original batch"
    r = await H.call("POST", f"/sap/admin/batch-corrections/{cid}/approve", a2, json={})
    assert r.status_code == 200 and r.json()["status"] == "approved", r.text
    assert await H.scalar("select batch_id::text from ams_sap_student_profiles where student_id = :u", u=uid) == b2
    assert (await H.call("POST", f"/sap/admin/batch-corrections/{cid}/approve", a2, json={})).status_code == 409, "a decided correction is final"
    await db_error("update ams_sap_batch_corrections set status = 'pending' where id = :c", "final", c=cid)
    await db_error("update ams_sap_student_profiles set batch_id = :b where student_id = :u", "approved correction", b=sc["batch"], u=uid)   # the GUC was switched off again
    # rejection needs a remark
    r = await H.call("POST", "/sap/admin/batch-corrections", a1, json={"student_id": uid, "to_batch_id": sc["batch"], "reason": "back again"})
    cid2 = r.json()["id"]
    assert (await H.call("POST", f"/sap/admin/batch-corrections/{cid2}/reject", a2, json={})).status_code == 422
    assert (await H.call("POST", f"/sap/admin/batch-corrections/{cid2}/reject", a2, json={"remark": "not needed"})).json()["status"] == "rejected"
    audit = await H.scalar("select count(*) from ams_audit_logs where action like 'sap.batch_correction.%' and entity_id = :c", c=cid)
    assert audit == 2, audit
    # a correction is refused while the student has an open admission
    sc2 = await H.scenario("cor_open")
    await H.apply(sc2)
    r = await H.call("POST", "/sap/admin/batch-corrections", a1, json={"student_id": str(sc2["uid"]), "to_batch_id": b2, "reason": "late"})
    cid3 = r.json()["id"]
    assert (await H.call("POST", f"/sap/admin/batch-corrections/{cid3}/approve", a2, json={})).status_code == 409


async def t_exactly_one_current_progression_even_under_concurrency():
    a = await H.admin_token()
    sc = await H.scenario("conc", open_window=False, eligible=False, with_fee=False)
    uid = str(sc["uid"])
    results = await asyncio.gather(*[
        H.call("POST", f"/sap/admin/students/{uid}/progression/correct", a, json={"term_id": H.W["terms"][1 + (i % 3)], "reason": f"concurrent {i}"}) for i in range(8)
    ])
    codes = sorted(r.status_code for r in results)
    assert codes.count(200) >= 1 and set(codes) <= {200, 409}, codes
    cur = await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u and is_current", u=uid)
    assert cur == 1, cur
    total = await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u", u=uid)
    assert total == 1 + codes.count(200), (total, codes)
    closed = await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u and not is_current and effective_to is not null", u=uid)
    assert closed == total - 1
    # concurrent INITIAL assignments for one student: exactly one wins
    uid2 = await H.mk_user("conc_init", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    body = {"items": [{"student_id": str(uid2)}], "batch_id": sc["batch"], "structure_id": H.W["structure"], "term_id": H.W["terms"][0]}
    rs = await asyncio.gather(*[H.call("POST", "/sap/admin/students/assignments/confirm", a, json=body) for _ in range(4)])
    assert sum(r.json()["ok_count"] for r in rs) == 1, [r.text for r in rs]
    assert await H.scalar("select count(*) from ams_sap_student_progression where student_id = :u and is_current", u=str(uid2)) == 1


async def t_progression_rules_and_database_guards():
    a = await H.admin_token()
    sc = await H.scenario("prog", open_window=False, eligible=False, with_fee=False)
    uid = str(sc["uid"])
    assert (await H.call("POST", f"/sap/admin/students/{uid}/progression/correct", a, json={"term_id": H.W["terms"][2], "reason": "  "})).status_code in (422,), "a reason is mandatory"
    assert (await H.call("POST", f"/sap/admin/students/{uid}/progression/correct", a, json={"term_id": H.W["terms"][0], "reason": "same"})).status_code == 409, "already at that term"
    r = await H.call("POST", f"/sap/admin/students/{uid}/progression/correct", a, json={"term_id": H.W["terms"][2], "reason": "Initial placement was wrong"})
    assert r.status_code == 200, r.text
    d = (await H.call("GET", f"/sap/admin/students/{uid}", a)).json()
    assert [h["cause"] for h in d["progression_history"]] == ["admin_assign", "correction"] and d["current_term"]["sequence_no"] == 3
    assert d["progression_history"][0]["is_current"] is False and d["progression_history"][0]["effective_to"]
    # a term of ANOTHER structure is refused (service and database)
    other = (await H.call("POST", "/sap/admin/programme-structures", a, json={"programme_id": str(H.W["prog"]), "name": "other fam", "terms": terms4()})).json()
    other_term = other["terms"][0]["id"]
    assert (await H.call("POST", f"/sap/admin/students/{uid}/progression/correct", a, json={"term_id": other_term, "reason": "x"})).status_code == 422
    await db_error("insert into ams_sap_student_progression (student_id, term_id, cause, is_current) values (:u, :t, 'correction', false)", "", u=uid, t=other_term)
    # history rows are append-only
    hid = d["progression_history"][0]["id"]
    await db_error("update ams_sap_student_progression set reason = 'edited' where id = :h", "closed, never edited", h=hid)
    await db_error("delete from ams_sap_student_progression where id = :h", "cannot be deleted", h=hid)
    await db_error("update ams_sap_student_progression set is_current = true, effective_to = null where id = :h", "", h=hid)       # second current row
    await db_error("insert into ams_sap_student_progression (student_id, term_id, cause, is_current) values (:u, :t, 'correction', true)", "", u=uid, t=H.W["terms"][1])
    # an unassigned student cannot be progressed
    lone = await H.mk_user("prog_lone", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    assert (await H.call("POST", f"/sap/admin/students/{lone}/progression/correct", a, json={"term_id": H.W["terms"][1], "reason": "x"})).status_code == 409


async def t_student_listing_filters_and_detail():
    a = await H.admin_token()
    sc = await H.scenario("lst", open_window=False, eligible=False, with_fee=False)
    lone = await H.mk_user("lst_lone", UserRole.STUDENT, program_id=H.W["prog"], college_id=H.W["college"])
    r = await H.call("GET", f"/sap/admin/students?batch_id={sc['batch']}", a)
    assert r.json()["total"] == 1 and r.json()["items"][0]["id"] == str(sc["uid"]) and r.json()["items"][0]["current_term"]["sequence_no"] == 1
    un = (await H.call("GET", f"/sap/admin/students?assigned=false&programme_id={H.W['prog']}&q={H.PFX}", a)).json()
    assert str(lone) in {i["id"] for i in un["items"]} and str(sc["uid"]) not in {i["id"] for i in un["items"]}
    assert (await H.call("GET", f"/sap/admin/students/{H.U['adm1']}", a)).status_code == 404, "staff are not students"
    assert (await H.call("GET", "/sap/admin/lookups/programmes", a)).status_code == 200
    assert (await H.call("GET", "/sap/admin/lookups/colleges", a)).status_code == 200
    assert (await H.call("GET", "/sap/admin/lookups/calendars", a)).status_code == 200


async def t_foundation_routes_are_admin_only_and_audited():
    st = await H.student_token((await H.scenario("fa_auth", open_window=False, eligible=False, with_fee=False))["key"])
    for m, p in (("GET", "/sap/admin/programme-structures"), ("POST", "/sap/admin/batches"), ("GET", "/sap/admin/students"), ("GET", "/sap/admin/batch-corrections")):
        r = await H.call(m, p, st, **({"json": {}} if m == "POST" else {}))
        assert r.status_code == 403, (m, p, r.status_code)
        assert (await H.call(m, p, None, **({"json": {}} if m == "POST" else {}))).status_code in (401, 403)
    n = await H.scalar("select count(*) from ams_audit_logs where action in ('sap.structure.create','sap.structure.activate','sap.batch.create','sap.student.assign','sap.progression.change')")
    assert n >= 5, n
    a = await H.admin_token()
    r = await H.call("GET", "/sap/admin/audit?entity_type=programme_structure", a)
    assert r.status_code == 200 and r.json()["total"] >= 2


TESTS = [
    ("term validation rules (pure)", t_term_validation_rules),
    ("structure: API validation, activation, immutability (API + database)", t_structure_api_validation_activation_and_immutability),
    ("structure: versioning, clone, activation retires the previous version", t_versioning_clone_and_activate_retires_previous),
    ("batches: programme-specific, unique, immutable programme/calendar", t_batches_are_programme_specific_and_unique),
    ("assignment: reviewed, validated per row, AMS fields untouched, DB guards", t_assignment_is_reviewed_validated_and_does_not_touch_ams_fields),
    ("batch correction: two-person approval, guards, audit", t_batch_correction_is_two_person),
    ("progression: exactly one current row under concurrency", t_exactly_one_current_progression_even_under_concurrency),
    ("progression: rules, history append-only, database guards", t_progression_rules_and_database_guards),
    ("students: listing filters and detail", t_student_listing_filters_and_detail),
    ("authorization and audit of the foundation routes", t_foundation_routes_are_admin_only_and_audited),
]

if __name__ == "__main__":
    entry("SAP foundations", TESTS)
