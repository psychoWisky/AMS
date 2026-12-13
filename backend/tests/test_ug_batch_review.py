"""UG batch review over HTTP on a DISPOSABLE database: after the CoE compiles a professional-year batch the Incharge Academic Cell (UG) decides - send to the Moderation Committee
or return to the CoE - and, before anything is published, may ask the CoE to take a returned batch back. Covers: who may read / act, the state machine and its refusals, the
publication gate (no moderation needed only after the Incharge returned it), the moderation proposal gate, notifications to the next person in the chain, and the history
(who / when / who holds it now) that the gradesheet page, the CoE and the Dean read. Run:
    cd backend && ./.venv/Scripts/python.exe -m tests.run_on_disposable tests.test_ug_batch_review"""
from tests import test_ug_workflow as T      # builds / reuses the disposable database and the UG world helpers (must come first)
from tests import test_ug_academic_rules as A
from tests import sap_harness as H

import uuid

from app.models.course import Course
from app.models.user import UserRole

W, api, uid = T.W, T.api, T.uid
PASS = dict(att=90, it=(30, 30, 0), pr=(20, 20), th=(60, 60))
S: dict = {}


async def _notes(entity_id=None) -> int:
    return await H.scalar("select count(*) from ams_notifications where entity_type = 'ug_batch_review'" + (" and user_id = :u" if entity_id else ""), u=entity_id)


async def t_world():
    await T.t_a_world()
    S["cal"] = await H.new_calendar("ugbr", 2103)
    async with H.AsyncSessionLocal() as db:
        c = Course(course_number=f"ZZBR{H.TAG}", title="ZZTEST batch review", department_id=W["d1"], credit_theory=2, credit_practical=1, course_type="both",
                   program_level="UG", category="core", credit_type="credit")
        db.add(c)
        await db.commit()
        W["course"]["br"] = c.id
    for k in ("b1", "b2"):
        await T.mk(k, UserRole.STUDENT, W["d1"], W["pa"])
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    assert (await A.mk_off("br@1", S["cal"], "br", 1))["eligible"] == 2
    S["sheet"] = await A.run_sheet("br@1", {"b1": PASS, "b2": PASS})
    out = await A.compile_(("b1", "b2"), S["cal"], 1)
    S["res"] = [c["result_id"] for c in out["compiled"]]
    S["body"] = {"calendar_id": str(S["cal"]), "program_id": str(W["pa"]), "professional_year": 1, "college_id": str(W["ug_college"])}
    await T.dean_of(W["pa"])


async def t_reading_the_batch_and_the_first_gate():
    q = f"/ug/batch-review?calendar_id={S['cal']}&program_id={W['pa']}&professional_year=1&college_id={W['ug_college']}"
    d = (await api("GET", q, "coe")).json()
    assert d["state"] is None and d["holder_code"] == "coe" and d["can"]["forward"] and d["compiled"] == 2 and d["published"] == 0, d
    for who in ("adm", "incv", "dean", "hod1", "fac1"):            # Super Admin, UG Incharge, Dean, the HOD and the teacher of the offering
        assert (await api("GET", q, who)).status_code == 200, who
    for who in ("incf", "fac2", "b1"):                              # out-of-scope Incharge, an unrelated teacher, a student
        assert (await api("GET", q, who)).status_code == 404, who
    by = (await api("GET", f"/ug/batch-review/by-sheet/{S['sheet']}", "fac1")).json()
    assert len(by) == 1 and by[0]["professional_year"] == 1 and by[0]["holder"] == "Controller of Examination" and by[0]["college_id"] == str(W["ug_college"]), by
    assert len((await api("GET", f"/ug/batch-review/by-batch?calendar_id={S['cal']}&program_id={W['pa']}&professional_year=1", "coe")).json()) == 1
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": S["res"]})
    assert not r.json()["published"] and all("forwarded" in e["detail"] for e in r.json()["errors"]), r.text
    assert (await api("POST", "/ug/batch-review/forward", "incv", json=S["body"])).status_code == 403
    assert (await api("POST", "/ug/batch-review/decide", "coe", json={**S["body"], "decision": "return"})).status_code == 403


async def _waiting(who):
    """Items of the UG batch review on the person's dashboard 'Needs your action' (the Request Tracker summary)."""
    return sum(1 for i in (await api("GET", "/requests/summary", who)).json()["action"] if i["module"] == "ug_batch_review")


async def t_forward_and_the_incharge_decision():
    assert (await api("POST", "/ug/batch-review/forward", "coe", json={**S["body"], "calendar_id": str(await H.new_calendar("ugbr_empty", 2104))})).status_code == 409   # nothing compiled
    assert (await api("POST", "/ug/batch-review/forward", "coe", json=S["body"])).json()["state"] == "with_incharge"
    assert (await api("POST", "/ug/batch-review/forward", "coe", json=S["body"])).status_code == 409                              # once
    assert await _notes(uid("incv")) >= 1, "the Incharge is notified"
    assert await _waiting("incv") == 1 and await _waiting("incf") == 0 and await _waiting("coe") == 0, "dashboard 'Needs your action': only the programme's Incharge"
    d = (await api("GET", f"/ug/batch-review?calendar_id={S['cal']}&program_id={W['pa']}&professional_year=1&college_id={W['ug_college']}", "incv")).json()
    assert d["holder_code"] == "incharge" and d["can"]["decide"] and not d["can"]["forward"], d
    # moderation cannot start before the Incharge sends the batch there
    r = await api("POST", "/ug/moderation/committees", "incv", json=S["body"])
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    for seat, who in ((1, "fac2"), (2, "fac3")):
        assert (await api("PUT", f"/ug/moderation/committees/{cid}/members", "incv", json={"seat": seat, "faculty_id": uid(who)})).status_code == 200
    r = await api("POST", f"/ug/moderation/committees/{cid}/proposals", "fac2", json={"no_grace": True, "remark": "x"})
    assert r.status_code == 409 and "sent this batch to moderation" in r.text, r.text
    assert (await api("POST", "/ug/batch-review/decide", "incf", json={**S["body"], "decision": "return"})).status_code == 404       # out-of-scope Incharge
    assert (await api("POST", "/ug/batch-review/decide", "incv", json={**S["body"], "decision": "later"})).status_code == 422
    assert (await api("POST", "/ug/batch-review/decide", "incv", json={**S["body"], "decision": "return"})).json()["state"] == "cleared"
    assert await _waiting("incv") == 0
    assert await _waiting("coe") == 1, "returned without moderation: the CoE has it to publish"
    assert (await api("POST", "/ug/batch-review/decide", "incv", json={**S["body"], "decision": "return"})).status_code == 409


async def t_recall_request_accept_reject():
    rr, dec = "/ug/batch-review/recall-request", "/ug/batch-review/recall-decision"
    assert (await api("POST", rr, "incv", json=S["body"])).status_code == 422                                                      # a reason is required
    assert (await api("POST", rr, "coe", json={**S["body"], "remark": "x"})).status_code == 403
    assert (await api("POST", rr, "incv", json={**S["body"], "remark": "Some marks look off"})).json()["state"] == "recall_requested"
    assert await _waiting("coe") == 1 and await _waiting("incv") == 0, "the CoE has the recall request waiting"
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": S["res"]})
    assert all("asked for this batch back" in e["detail"] for e in r.json()["errors"]), r.text                                     # the CoE must answer first
    assert (await api("POST", dec, "incv", json={**S["body"], "accept": True})).status_code == 403
    assert (await api("POST", dec, "coe", json={**S["body"], "accept": False})).status_code == 422                                 # reject needs a remark
    assert (await api("POST", dec, "coe", json={**S["body"], "accept": False, "remark": "Marks were verified"})).json()["state"] == "cleared"
    assert (await api("POST", rr, "incv", json={**S["body"], "remark": "Dean asked for moderation"})).json()["state"] == "recall_requested"
    assert (await api("POST", dec, "coe", json={**S["body"], "accept": True})).json()["state"] == "with_incharge"                  # back with the Incharge
    d = (await api("GET", f"/ug/batch-review?calendar_id={S['cal']}&program_id={W['pa']}&professional_year=1&college_id={W['ug_college']}", "incv")).json()
    assert d["holder_code"] == "incharge" and d["can"]["decide"], d


async def t_return_then_publish_without_moderation_and_the_history():
    assert (await api("POST", "/ug/batch-review/decide", "incv", json={**S["body"], "decision": "return", "remark": "No moderation needed"})).json()["state"] == "cleared"
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [S["res"][0]]})
    assert r.json()["published"] == [S["res"][0]] and not r.json()["errors"], r.text
    assert await H.scalar("select new_value->>'moderation' from ams_audit_logs where action = 'ug.result.publish' and entity_id = :r", r=S["res"][0]) == "no_moderation"
    assert (await api("POST", "/ug/batch-review/recall-request", "incv", json={**S["body"], "remark": "too late"})).status_code == 409   # something is published
    q = f"/ug/batch-review?calendar_id={S['cal']}&program_id={W['pa']}&professional_year=1&college_id={W['ug_college']}"
    for who in ("coe", "incv", "dean", "hod1", "fac1", "adm"):
        d = (await api("GET", q, who)).json()
        acts = [h["action"] for h in d["history"]]
        assert acts[0].startswith("Compiled") and any(a.startswith("Forwarded") for a in acts) and any("Returned to the Controller" in a for a in acts) \
            and any("Accepted" in a for a in acts) and any("Rejected" in a for a in acts) and acts[-1].startswith("Published"), (who, acts)
        assert all(h["at"] and h["by"] for h in d["history"]), d["history"]
    h = (await api("GET", q, "coe")).json()["history"]
    assert next(x for x in h if x["action"].startswith("Rejected"))["remark"] == "Marks were verified"
    assert next(x for x in h if "Returned to the Controller" in x["action"])["role"] == "Incharge Academic Cell (UG)"
    lst = (await api("GET", "/ug/batch-review/list", "incv")).json()
    assert any(b["calendar_id"] == str(S["cal"]) and "history" not in b for b in lst)
    assert (await api("GET", "/ug/batch-review/list", "fac1")).status_code == 403


async def t_two_colleges_of_one_programme_are_separate_batches():
    """The BVSc-style case: one programme, two colleges. Each college's students form their own batch (forward / decide / publish / committee), each college's Dean sees only theirs."""
    from app.models.user import College, CollegeProgram
    async with H.AsyncSessionLocal() as db:
        col2 = College(name=f"ZZTEST College B {H.TAG}", code=f"ZZTCB{H.TAG}"[:20])
        db.add(col2)
        await db.flush()
        db.add(CollegeProgram(college_id=col2.id, program_id=W["pa"]))
        await db.commit()
        W["college_b"] = col2.id
    await T.mk("dean_b", UserRole.ASSOCIATE_DEAN, college=W["college_b"])
    cal = await H.new_calendar("ugbr2", 2104)
    async with H.AsyncSessionLocal() as db:
        c = Course(course_number=f"ZZBR2{H.TAG}", title="ZZTEST batch review 2", department_id=W["d1"], credit_theory=2, credit_practical=1, course_type="both",
                   program_level="UG", category="core", credit_type="credit")
        db.add(c)
        await db.commit()
        W["course"]["br2"] = c.id
    for k in ("ca", "cb"):
        await T.mk(k, UserRole.STUDENT, W["d1"], W["pa"])
        assert (await api("PUT", f"/ug/students/{uid(k)}/professional-year", "adm", json={"professional_year": 1})).status_code == 200
    await H.sql("update ams_users set college_id = :c where id = :u", c=W["college_b"], u=W["u"]["cb"])
    assert (await A.mk_off("br2@1", cal, "br2", 1))["eligible"] == 2
    await A.run_sheet("br2@1", {"ca": PASS, "cb": PASS})
    out = await A.compile_(("ca", "cb"), cal, 1)
    res = {c["student_id"]: c["result_id"] for c in out["compiled"]}
    base = {"calendar_id": str(cal), "program_id": str(W["pa"]), "professional_year": 1}
    ba, bb = {**base, "college_id": str(W["ug_college"])}, {**base, "college_id": str(W["college_b"])}
    by = (await api("GET", f"/ug/batch-review/by-batch?calendar_id={cal}&program_id={W['pa']}&professional_year=1", "coe")).json()
    assert {b["college_id"] for b in by} == {str(W["ug_college"]), str(W["college_b"])} and all(b["compiled"] == 1 for b in by), by
    assert (await api("POST", "/ug/batch-review/forward", "coe", json={**base, "college_id": str(uuid.uuid4())})).status_code == 404            # a college that does not offer it
    assert (await api("POST", "/ug/batch-review/forward", "coe", json=bb)).json()["state"] == "with_incharge"                                      # forward B only
    refused = lambda r: {e["result_id"]: e["detail"] for e in r.json()["errors"]}                                                                    # noqa: E731
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [res[uid("ca")], res[uid("cb")]]})
    d = refused(r)
    assert "forwarded" in d[res[uid("ca")]] and "has not decided" in d[res[uid("cb")]], d
    assert (await api("POST", "/ug/batch-review/decide", "incv", json={**bb, "decision": "return"})).json()["state"] == "cleared"
    r = await api("POST", "/ug/results/coe/publish", "coe", json={"result_ids": [res[uid("ca")], res[uid("cb")]]})
    assert r.json()["published"] == [res[uid("cb")]] and "forwarded" in refused(r)[res[uid("ca")]], r.text                                          # B published, A still waits
    rows = (await api("GET", "/results/tracking", "cb")).json()["rows"]                                                                              # Result Tracking counts the published UG result
    assert rows and all(r["status"] == "compiled" for r in rows if r["course_code"] == f"ZZBR2{H.TAG}"), rows
    # each Dean sees only their own college's batch and committee
    q = lambda col: f"/ug/batch-review?calendar_id={cal}&program_id={W['pa']}&professional_year=1&college_id={col}"                                   # noqa: E731
    assert (await api("GET", q(W["college_b"]), "dean_b")).status_code == 200 and (await api("GET", q(W["ug_college"]), "dean_b")).status_code == 404
    assert (await api("GET", q(W["ug_college"]), "dean")).status_code == 200 and (await api("GET", q(W["college_b"]), "dean")).status_code == 404
    assert (await api("POST", "/ug/moderation/committees", "incv", json={**ba, "college_id": str(uuid.uuid4())})).status_code == 400                 # not a college of the programme
    r = await api("POST", "/ug/moderation/committees", "incv", json=ba)
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    assert (await api("GET", f"/ug/moderation/committees/{cid}", "dean_b")).status_code == 404 and (await api("GET", f"/ug/moderation/committees/{cid}", "dean")).status_code == 200
    assert [c["college_id"] for c in (await api("GET", "/ug/moderation/committees", "dean_b")).json()] == []
    assert await H.scalar("select count(*) from ams_ug_batch_reviews where calendar_id = :c", c=cal) == 1


TESTS = [
    ("world: a compiled UG batch", t_world),
    ("READ + GATE: who may read the batch; publishing needs the forward first; roles", t_reading_the_batch_and_the_first_gate),
    ("FORWARD + DECIDE: forward once, Incharge notified, moderation not startable before the decision, scope, return -> cleared", t_forward_and_the_incharge_decision),
    ("RECALL: reason required, CoE accepts / rejects, publish blocked while a request is open", t_recall_request_accept_reject),
    ("TWO COLLEGES: a programme in two colleges has two separate batches, committees and Deans", t_two_colleges_of_one_programme_are_separate_batches),
    ("PUBLISH without moderation after the Incharge's return; recall refused once published; history for every role", t_return_then_publish_without_moderation_and_the_history),
]

if __name__ == "__main__":
    H.entry("UG batch review", TESTS, world=False, level="UG")
