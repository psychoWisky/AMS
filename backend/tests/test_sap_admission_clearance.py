"""SAP Phase 2, slices 2-3 — admission windows, eligibility, applications, and the clearance workflow (templates, versioned submissions,
review/return/resubmission, reopening, document security).

Run:  cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_admission_clearance"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import asyncio
import os
import uuid
from pathlib import Path

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.config import settings
from app.models.user import UserRole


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


async def t_window_creation_rules_and_lifecycle():
    a = await H.admin_token()
    cal = await H.new_calendar("w1")
    b = (await H.call("POST", "/sap/admin/batches", a, json={"programme_id": str(H.W["prog"]), "admission_calendar_id": str(cal), "name": f"W1-{H.TAG}"})).json()["id"]
    body = {"name": "W", "college_id": str(H.W["college"]), "programme_id": str(H.W["prog"]), "calendar_id": str(cal), "batch_id": b, "target_term_id": H.W["terms"][1]}
    assert (await H.call("POST", "/sap/admin/windows", a, json={**body, "programme_id": str(H.W["prog_b"])})).status_code == 422, "programme not offered by that college / batch of another programme"
    cb = (await H.call("POST", "/sap/admin/batches", a, json={"programme_id": str(H.W["prog_b"]), "admission_calendar_id": str(cal), "name": f"W1b-{H.TAG}"})).json()["id"]
    assert (await H.call("POST", "/sap/admin/windows", a, json={**body, "batch_id": cb})).status_code == 422, "the batch must belong to the programme"
    r = await H.call("POST", "/sap/admin/windows", a, json=body)
    assert r.status_code == 201 and r.json()["status"] == "draft", r.text
    wid = r.json()["id"]
    assert (await H.call("POST", "/sap/admin/windows", a, json=body)).status_code == 409, "one window per programme/calendar/batch/term"
    assert (await H.call("POST", f"/sap/admin/windows/{wid}/close", a)).status_code == 409, "only an open window can be closed"
    assert (await H.call("POST", f"/sap/admin/windows/{wid}/open", a)).json()["status"] == "open"
    assert (await H.call("POST", f"/sap/admin/windows/{wid}/open", a)).status_code == 409
    assert (await H.call("POST", f"/sap/admin/windows/{wid}/close", a)).json()["status"] == "closed"
    assert (await H.call("POST", f"/sap/admin/windows/{wid}/open", a)).json()["status"] == "open", "an administrator may reopen a window"
    await db_error("update ams_sap_admission_windows set status = 'draft' where id = :w", "cannot return to draft", w=wid)
    await db_error("update ams_sap_admission_windows set batch_id = :b where id = :w", "immutable", b=cb, w=wid)
    await db_error("delete from ams_sap_admission_windows where id = :w", "cannot be deleted", w=wid)
    assert (await H.call("GET", "/sap/admin/windows", a)).status_code == 200
    n = await H.scalar("select count(*) from ams_audit_logs where action in ('sap.window.create','sap.window.open','sap.window.close') and entity_id = :w", w=wid)
    assert n == 4, n


async def t_eligibility_review_and_confirmation():
    sc = await H.scenario("el", eligible=False, with_fee=False)
    a = sc["admin"]
    other = await H.add_student(sc, "el2", eligible=False)
    cands = (await H.call("GET", f"/sap/admin/windows/{sc['window']}/candidates", a)).json()
    assert {c["student_id"] for c in cands} == {str(sc["uid"]), str(other["uid"])}
    assert all(c["eligibility"] is None and c["blocks"] == [] and c["current_term"]["sequence_no"] == 1 for c in cands)
    await H.sql("update ams_users set is_active = false where id = :u", u=str(other["uid"]))
    await H.sql("update ams_users set program_id = :p where id = :u", p=str(H.W["prog_b"]), u=str(sc["uid"]))
    cands = {c["student_id"]: c for c in (await H.call("GET", f"/sap/admin/windows/{sc['window']}/candidates", a)).json()}
    assert cands[str(other["uid"])]["blocks"] == ["inactive"] and cands[str(sc["uid"])]["blocks"] == ["programme_mismatch"]
    r = await H.call("POST", f"/sap/admin/windows/{sc['window']}/eligibility", a, json={"decisions": [
        {"student_id": str(sc["uid"]), "state": "eligible"}, {"student_id": str(other["uid"]), "state": "eligible"},
        {"student_id": str(sc["uid"]), "state": "ineligible"}, {"student_id": str(sc["uid"]), "state": "maybe"}]})
    res = r.json()["results"]
    assert [x["ok"] for x in res] == [False, False, False, False], res           # blockers, blank reason, unknown state
    await H.sql("update ams_users set is_active = true where id = :u", u=str(other["uid"]))
    await H.sql("update ams_users set program_id = :p where id = :u", p=str(H.W["prog"]), u=str(sc["uid"]))
    r = await H.call("POST", f"/sap/admin/windows/{sc['window']}/eligibility", a, json={"decisions": [
        {"student_id": str(sc["uid"]), "state": "eligible"}, {"student_id": str(other["uid"]), "state": "ineligible", "reason": "Dues pending"}]})
    assert r.json()["ok_count"] == 2, r.text
    st = await H.call("GET", "/sap/student/status", sc["token"])
    assert st.json()["windows"][0]["can_apply"] is True and st.json()["current_term"]["sequence_no"] == 1
    ost = await H.call("GET", "/sap/student/status", other["token"])
    assert ost.json()["windows"] == [], "an ineligible student is shown no window"
    # no admin decision after application, none after the window closes
    await H.apply(sc)
    r = await H.call("POST", f"/sap/admin/windows/{sc['window']}/eligibility", a, json={"decisions": [{"student_id": str(sc["uid"]), "state": "ineligible", "reason": "late"}]})
    assert r.json()["results"][0]["ok"] is False and "already applied" in r.json()["results"][0]["detail"]
    await H.call("POST", f"/sap/admin/windows/{sc['window']}/close", a)
    assert (await H.call("POST", f"/sap/admin/windows/{sc['window']}/eligibility", a, json={"decisions": [{"student_id": str(other["uid"]), "state": "eligible"}]})).status_code == 409
    # a student of another batch is "not in this window's batch"
    foreign = await H.scenario("el_foreign", open_window=False, eligible=False, with_fee=False)
    w2 = await H.call("POST", f"/sap/admin/windows/{foreign['window']}/eligibility", a, json={"decisions": [{"student_id": str(sc["uid"]), "state": "eligible"}]})
    assert w2.json()["results"][0]["ok"] is False


async def t_application_rules():
    sc = await H.scenario("ap", open_window=False, eligible=False, with_fee=False)
    a, tok = sc["admin"], sc["token"]
    body = {"window_id": sc["window"]}
    assert (await H.call("POST", "/sap/student/admissions", tok, json=body)).status_code == 409, "draft window"
    await H.call("POST", f"/sap/admin/windows/{sc['window']}/open", a)
    assert (await H.call("POST", "/sap/student/admissions", tok, json=body)).status_code == 403, "not confirmed eligible"
    await H.call("POST", f"/sap/admin/windows/{sc['window']}/eligibility", a, json={"decisions": [{"student_id": str(sc["uid"]), "state": "ineligible", "reason": "no"}]})
    assert (await H.call("POST", "/sap/student/admissions", tok, json=body)).status_code == 403, "ineligible"
    await H.call("POST", f"/sap/admin/windows/{sc['window']}/eligibility", a, json={"decisions": [{"student_id": str(sc["uid"]), "state": "eligible"}]})
    assert (await H.call("POST", "/sap/student/admissions", tok, json={"window_id": str(uuid.uuid4())})).status_code == 404
    assert (await H.call("POST", "/sap/student/admissions", tok, json={**body, "student_id": str(H.U["adm1"])})).status_code == 422, "the student id is never accepted from the client"
    r = await H.call("POST", "/sap/student/admissions", tok, json=body)
    assert r.status_code == 201 and r.json()["status"] == "applied" and r.json()["clearance"]["status"] == "not_submitted", r.text
    assert (await H.call("POST", "/sap/student/admissions", tok, json=body)).status_code == 409, "no duplicate application"
    # the database refuses an admission whose programme/batch does not match the window, whatever the service does
    other = await H.scenario("ap_other", eligible=False, with_fee=False)
    await db_error("""insert into ams_sap_semester_admissions (student_id, window_id, target_term_id, calendar_id, from_progression_id, status)
        select :u, :w, w.target_term_id, w.calendar_id, p.id, 'applied' from ams_sap_admission_windows w, ams_sap_student_progression p
        where w.id = :w and p.student_id = :u and p.is_current""", "programme and batch must match", u=str(other["uid"]), w=sc["window"])
    # an AMS programme change after assignment blocks a NEW application (consistency is enforced by SAP, AMS PATCH is untouched)
    late = await H.add_student(sc, "ap_late")
    await H.sql("update ams_users set program_id = :p where id = :u", p=str(H.W["prog_b"]), u=str(late["uid"]))
    assert (await H.call("POST", "/sap/student/admissions", late["token"], json=body)).status_code == 409


async def t_closed_window_blocks_new_applications_only():
    sc = await H.scenario("cw")
    second = await H.add_student(sc, "cw2")
    await H.apply(sc)
    assert (await H.upload_clearance(sc)).status_code == 201
    await H.call("POST", f"/sap/admin/windows/{sc['window']}/close", sc["admin"])
    r = await H.call("POST", "/sap/student/admissions", second["token"], json={"window_id": sc["window"]})
    assert r.status_code == 409, "a closed window takes no new applications"
    # the existing application is intact and continues to work: review, approval, obligation
    v = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()
    assert v["status"] == "applied" and v["clearance"]["status"] == "submitted"
    assert (await H.approve_clearance(sc)).status_code == 200
    v = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()
    assert v["status"] == "clearance_approved" and v["obligation"]["payable"] is True
    assert (await H.call("GET", f"/sap/admin/admissions?window_id={sc['window']}", sc["admin"])).json()["total"] == 1


async def t_clearance_template_publish_versions_and_download():
    a = await H.admin_token()
    sc = await H.scenario("tpl")
    await H.apply(sc)
    assert (await H.call("GET", f"/sap/student/admissions/{sc['admission']}/clearance-template", sc["token"])).status_code == 404, "no template published yet"
    bad = await H.call("POST", "/sap/admin/clearance-templates", a, files={"file": ("form.txt", b"not a pdf", "text/plain")})
    assert bad.status_code == 400
    fake = await H.call("POST", "/sap/admin/clearance-templates", a, files={"file": ("form.pdf", b"%PDF-1.4 garbage", "application/pdf")})
    assert fake.status_code == 400, "a file that only starts with %PDF- is rejected"
    r = await H.call("POST", "/sap/admin/clearance-templates", a, files=H.pdf_file("tpl-g1", "AVFU clearance.pdf"), data={"note": "global v1"})
    assert r.status_code == 201 and r.json()["version"] >= 1 and r.json()["window_id"] is None, r.text
    g1 = r.json()["version"]
    d = await H.call("GET", f"/sap/student/admissions/{sc['admission']}/clearance-template", sc["token"])
    assert d.status_code == 200 and d.content.startswith(b"%PDF-") and d.headers["x-content-type-options"] == "nosniff" and "attachment" in d.headers["content-disposition"]
    r = await H.call("POST", "/sap/admin/clearance-templates", a, files=H.pdf_file("tpl-g2"))
    assert r.json()["version"] == g1 + 1
    tpls = [t for t in (await H.call("GET", "/sap/admin/clearance-templates", a)).json() if t["window_id"] is None]
    assert sum(t["is_active"] for t in tpls) == 1, "exactly one active global template"
    # a window-specific template overrides the global one
    r = await H.call("POST", "/sap/admin/clearance-templates", a, files=H.pdf_file("tpl-w"), data={"window_id": sc["window"]})
    assert r.status_code == 201 and r.json()["window_id"] == sc["window"]
    tid = r.json()["id"]
    await db_error("update ams_sap_clearance_form_templates set version = 99 where id = :t", "immutable", t=tid)
    await db_error("delete from ams_sap_clearance_form_templates where id = :t", "retained", t=tid)
    fid = await H.scalar("select file_id::text from ams_sap_clearance_form_templates where id = :t", t=tid)
    got = await H.call("GET", f"/sap/student/admissions/{sc['admission']}/clearance-template", sc["token"])
    assert got.status_code == 200
    # ownerless template files are readable by students; they cannot be confused with a private file
    assert (await H.call("GET", f"/sap/student/files/{fid}", sc["token"])).status_code == 200
    await H.sql("delete from ams_sap_clearance_form_templates where window_id = :w", w=sc["window"]) if False else None


async def t_clearance_submit_return_resubmit_approve_with_full_history():
    sc = await H.scenario("cl")
    a, tok = sc["admin"], sc["token"]
    await H.apply(sc)
    cid = await H.case_id(sc)
    r = await H.upload_clearance(sc, "v1")
    assert r.status_code == 201 and r.json()["version"] == 1
    assert (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", tok)).json()["clearance"]["status"] == "submitted"
    assert (await H.upload_clearance(sc)).status_code == 409, "cannot upload while awaiting review"
    # returning needs a real remark
    for bad in (None, "", "   \n\t "):
        assert (await H.call("POST", f"/sap/admin/clearance/{cid}/return", a, json={"remark": bad})).status_code == 422, repr(bad)
    r = await H.call("POST", f"/sap/admin/clearance/{cid}/return", a, json={"remark": "Signature of the warden is missing."})
    assert r.status_code == 200 and r.json()["status"] == "returned_for_correction"
    v = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", tok)).json()
    assert v["clearance"]["latest_remark"] == "Signature of the warden is missing." and v["clearance"]["can_upload"] is True
    assert (await H.call("POST", f"/sap/admin/clearance/{cid}/return", a, json={"remark": "again"})).status_code == 409, "nothing awaiting review"
    r = await H.upload_clearance(sc, "v2")
    assert r.status_code == 201 and r.json()["version"] == 2
    assert (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", tok)).json()["clearance"]["status"] == "resubmitted"
    assert (await H.approve_clearance(sc, "Looks fine")).status_code == 200
    # complete history for the student and the administrator; nothing overwritten
    hist = (await H.call("GET", f"/sap/admin/clearance/{cid}", a)).json()["history"]
    assert [h["version"] for h in hist] == [1, 2]
    assert [r["decision"] for r in hist[0]["reviews"]] == ["returned"] and hist[0]["reviews"][0]["remark"].startswith("Signature")
    assert [r["decision"] for r in hist[1]["reviews"]] == ["approved"]
    assert hist[0]["submitted_by"] == str(sc["uid"]) and hist[0]["submitted_at"] and hist[0]["reviews"][0]["reviewed_by"] == str(H.U["adm1"]) and hist[0]["reviews"][0]["reviewed_at"]
    sh = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", tok)).json()["clearance"]["history"]
    assert [h["version"] for h in sh] == [1, 2]
    for h in hist:                                                  # both versions are still stored and downloadable
        f = await H.call("GET", f"/sap/student/files/{h['file']['id']}", tok)
        assert f.status_code == 200 and f.content.startswith(b"%PDF-")
        assert (Path(settings.UPLOAD_DIR) / "sap" / h["file"]["id"]).is_dir()
    assert hist[0]["file"]["sha256"] != hist[1]["file"]["sha256"]
    # administrator document access is audited
    assert (await H.call("GET", f"/sap/admin/files/{hist[0]['file']['id']}", a)).status_code == 200
    assert await H.scalar("select count(*) from ams_audit_logs where action = 'sap.file.read' and entity_id = :f", f=hist[0]["file"]["id"]) == 1


async def t_approved_clearance_cannot_be_replaced_only_admin_reopens_with_remark():
    sc = await H.scenario("ro")
    a, tok = sc["admin"], sc["token"]
    await H.to_payable(sc)
    cid = await H.case_id(sc)
    assert (await H.upload_clearance(sc)).status_code == 409, "a student cannot replace an approved clearance"
    assert (await H.call("POST", f"/sap/student/admissions/{sc['admission']}/clearance/reopen", tok, json={"remark": "x"})).status_code in (404, 405)
    assert (await H.call("POST", f"/sap/admin/clearance/{cid}/reopen", tok, json={"remark": "x"})).status_code == 403, "a student cannot reopen"
    for bad in (None, "  "):
        assert (await H.call("POST", f"/sap/admin/clearance/{cid}/reopen", a, json={"remark": bad})).status_code == 422
    r = await H.call("POST", f"/sap/admin/clearance/{cid}/reopen", a, json={"remark": "Hostel dues certificate was withdrawn."})
    assert r.status_code == 200 and r.json()["status"] == "returned_for_correction", r.text
    v = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", tok)).json()
    assert v["status"] == "applied", "the admission falls back until clearance is approved again"
    assert v["clearance"]["latest_remark"] == "Hostel dues certificate was withdrawn." and v["obligation"]["payable"] is False
    assert (await H.start_online(sc)).status_code == 409 and (await H.start_offline(sc)).status_code == 409, "payment needs the LATEST clearance approved"
    assert (await H.call("POST", f"/sap/admin/clearance/{cid}/approve", a, json={})).status_code == 409, "nothing new to approve yet"
    assert (await H.call("POST", f"/sap/admin/clearance/{cid}/reopen", a, json={"remark": "again"})).status_code == 409, "only an approved clearance can be reopened"
    assert (await H.upload_clearance(sc, "v2")).json()["version"] == 2
    assert (await H.start_online(sc)).status_code == 409, "a new version awaiting review does not restore payment"
    assert (await H.approve_clearance(sc)).status_code == 200
    v = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", tok)).json()
    assert v["status"] == "clearance_approved" and v["obligation"]["payable"] is True and v["obligation"]["id"] == sc["obligation"], "the same obligation is reused"
    assert (await H.start_offline(sc)).status_code == 201
    hist = (await H.call("GET", f"/sap/admin/clearance/{cid}", a)).json()["history"]
    assert [[x["decision"] for x in h["reviews"]] for h in hist] == [["approved", "reopened"], ["approved"]], "the earlier approval is preserved"
    assert await H.scalar("select count(*) from ams_audit_logs where action = 'sap.clearance.reopen' and entity_id = :c", c=cid) == 1


async def t_reopen_after_payment_confirmation_blocks_final_confirmation():
    sc = await H.scenario("rop")
    await H.to_payable(sc)
    p = (await H.start_offline(sc)).json()
    assert (await H.call("POST", f"/sap/student/payments/{p['id']}/evidence", sc["token"], files=H.pdf_file("rcpt"))).status_code == 201
    r = await H.call("POST", f"/sap/admin/payments/{p['id']}/offline-review", sc["admin"], json={"decision": "confirm", "verified_against_records": True})
    assert r.status_code == 200, r.text
    assert (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()["status"] == "awaiting_confirmation"
    cid = await H.case_id(sc)
    assert (await H.call("POST", f"/sap/admin/clearance/{cid}/reopen", sc["admin"], json={"remark": "form withdrawn"})).status_code == 200
    v = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()
    assert v["status"] == "applied" and v["obligation"]["status"] == "paid" and v["payments"][0]["status"] == "confirmed", "the payment is preserved"
    assert (await H.call("POST", f"/sap/admin/admissions/{sc['admission']}/confirm", sc["admin"])).status_code == 409
    assert (await H.upload_clearance(sc, "v2")).status_code == 201
    assert (await H.approve_clearance(sc)).status_code == 200
    assert (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()["status"] == "awaiting_confirmation"


async def t_document_validation_and_cross_student_isolation():
    sc = await H.scenario("doc")
    other = await H.add_student(sc, "doc2")
    await H.apply(sc)
    await H.apply(other)
    up = f"/sap/student/admissions/{sc['admission']}/clearance"
    assert (await H.call("POST", up, sc["token"], files={"file": ("a.pdf", b"", "application/pdf")})).status_code == 400, "empty"
    assert (await H.call("POST", up, sc["token"], files={"file": ("a.png", b"\x89PNG....", "image/png")})).status_code == 400, "images are not accepted"
    assert (await H.call("POST", up, sc["token"], files={"file": ("a.pdf", b"<html>%PDF-</html>", "application/pdf")})).status_code == 400, "wrong signature"
    assert (await H.call("POST", up, sc["token"], files={"file": ("a.pdf", H.pdf("x"), "text/html")})).status_code == 400, "wrong declared type"
    big = H.pdf("big") + b"0" * (settings.MAX_FILE_SIZE_MB * 1024 * 1024)
    assert (await H.call("POST", up, sc["token"], files={"file": ("a.pdf", big, "application/pdf")})).status_code == 413, "size limit"
    assert (await H.call("POST", up, sc["token"], files={"file": ("../../evil.pdf", H.pdf("trav"), "application/pdf")})).status_code == 201, "client names are metadata only"
    hist = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()["clearance"]["history"]
    fid = hist[0]["file"]["id"]
    assert hist[0]["file"]["name"] == "evil.pdf"
    stored = list((Path(settings.UPLOAD_DIR) / "sap" / fid).iterdir())
    assert len(stored) == 1 and len(stored[0].stem) == 32 and stored[0].suffix == ".pdf", stored
    # a failed upload leaves no orphan file behind
    before = {p.name for p in (Path(settings.UPLOAD_DIR) / "sap").iterdir()}
    assert (await H.call("POST", up, sc["token"], files=H.pdf_file("again"))).status_code == 409   # pending review
    assert {p.name for p in (Path(settings.UPLOAD_DIR) / "sap").iterdir()} == before, "no orphan file after a refused upload"
    # isolation
    assert (await H.call("GET", f"/sap/student/files/{fid}", other["token"])).status_code == 404, "another student's file is a 404"
    assert (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", other["token"])).status_code == 404
    assert (await H.call("POST", f"/sap/student/admissions/{sc['admission']}/clearance", other["token"], files=H.pdf_file("hijack"))).status_code == 404
    assert (await H.call("GET", f"/sap/student/files/{uuid.uuid4()}", other["token"])).status_code == 404
    assert (await H.call("GET", f"/sap/admin/files/{fid}", other["token"])).status_code == 403
    assert (await H.call("GET", f"/sap/student/files/{fid}", None)).status_code in (401, 403)
    mine = (await H.call("GET", "/sap/student/admissions", other["token"])).json()
    assert len(mine) == 1 and mine[0]["id"] == other["admission"]


async def t_database_protects_clearance_and_file_history():
    sc = await H.scenario("dbp")
    await H.to_payable(sc)
    cid = await H.case_id(sc)
    sub = await H.scalar("select id::text from ams_sap_clearance_submissions where case_id = :c", c=cid)
    rev = await H.scalar("select id::text from ams_sap_clearance_reviews where submission_id = :s", s=sub)
    fid = await H.scalar("select file_id::text from ams_sap_clearance_submissions where id = :s", s=sub)
    for tbl, row in (("ams_sap_clearance_reviews", rev), ("ams_sap_clearance_submissions", sub), ("ams_sap_files", fid)):
        await db_error(f"update {tbl} set id = id where id = :r", "append-only", r=row)
        await db_error(f"delete from {tbl} where id = :r", "append-only", r=row)
    await db_error("truncate ams_sap_clearance_reviews", "append-only")
    await db_error("insert into ams_sap_clearance_reviews (submission_id, decision, remark, reviewed_by) values (:s, 'returned', '   ', :u)", "ck_sap_clearance_review_remark", s=sub, u=str(H.U["adm1"]))
    await db_error("insert into ams_sap_clearance_reviews (submission_id, decision, remark, reviewed_by) values (:s, 'reopened', null, :u)", "ck_sap_clearance_review_remark", s=sub, u=str(H.U["adm1"]))
    await db_error("insert into ams_sap_clearance_reviews (submission_id, decision, reviewed_by) values (:s, 'approved', :u)", "uq_sap_clearance_one_initial_decision", s=sub, u=str(H.U["adm1"]))
    # clearance is derived from the history, never from the cached status: forging the status does not unlock payment
    sc2 = await H.scenario("dbp2")
    await H.apply(sc2)
    await H.sql("update ams_sap_clearance_cases set status = 'approved' where admission_id = :a", a=sc2["admission"])
    assert (await H.call("GET", f"/sap/student/admissions/{sc2['admission']}", sc2["token"])).json()["clearance"]["approved"] is False
    assert (await H.call("POST", f"/sap/admin/admissions/{sc2['admission']}/confirm", sc2["admin"])).status_code == 409


async def t_approval_needs_an_active_fee_structure_and_is_atomic():
    sc = await H.scenario("nofee", with_fee=False)
    await H.apply(sc)
    assert (await H.upload_clearance(sc)).status_code == 201
    r = await H.approve_clearance(sc)
    assert r.status_code == 409 and "fee structure" in r.text, r.text
    assert await H.scalar("select count(*) from ams_sap_clearance_reviews where submission_id in (select s.id from ams_sap_clearance_submissions s join ams_sap_clearance_cases c on c.id = s.case_id where c.admission_id = :a)", a=sc["admission"]) == 0, "the refused approval left no review"
    assert (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()["clearance"]["status"] == "submitted"
    fr = await H.call("POST", "/sap/admin/fee-structures", sc["admin"], json={"programme_id": str(H.W["prog"]), "calendar_id": str(sc["cal"]), "term_id": H.W["terms"][1], "lines": [{"component_id": H.W["component"], "amount": "500.00"}]})
    assert (await H.call("POST", f"/sap/admin/fee-structures/{fr.json()['id']}/activate", sc["admin"])).status_code == 200
    assert (await H.approve_clearance(sc)).status_code == 200


async def t_concurrent_reviews_issue_one_obligation():
    sc = await H.scenario("cr")
    await H.apply(sc)
    assert (await H.upload_clearance(sc)).status_code == 201
    cid = await H.case_id(sc)
    rs = await asyncio.gather(*[H.call("POST", f"/sap/admin/clearance/{cid}/approve", sc["admin"], json={}) for _ in range(6)])
    codes = sorted(r.status_code for r in rs)
    assert codes == [200] + [409] * 5, codes
    assert await H.scalar("select count(*) from ams_sap_fee_obligations where admission_id = :a and status <> 'cancelled'", a=sc["admission"]) == 1
    assert await H.scalar("select count(*) from ams_sap_clearance_reviews r join ams_sap_clearance_submissions s on s.id = r.submission_id where s.case_id = :c", c=cid) == 1


async def t_admin_authorization_and_cross_scope():
    sc = await H.scenario("auth")
    await H.apply(sc)
    cid = await H.case_id(sc)
    st = sc["token"]
    for m, p in (("GET", "/sap/admin/windows"), ("POST", "/sap/admin/windows"), ("GET", "/sap/admin/clearance"), (
            "POST", f"/sap/admin/clearance/{cid}/approve"), ("POST", f"/sap/admin/admissions/{sc['admission']}/confirm"), ("GET", "/sap/admin/audit"), ("GET", "/sap/admin/clearance-templates")):
        assert (await H.call(m, p, st, **({"json": {}} if m == "POST" else {}))).status_code == 403, (m, p)
    adm = sc["admin"]
    for m, p in (("GET", "/sap/student/status"), ("POST", "/sap/student/admissions"), ("GET", "/sap/student/admissions")):
        assert (await H.call(m, p, adm, **({"json": {}} if m == "POST" else {}))).status_code == 403, (m, p)
    q = (await H.call("GET", "/sap/admin/clearance", adm)).json()
    assert q["total"] >= 0 and all(i["status"] in ("submitted", "resubmitted") for i in q["items"])


TESTS = [
    ("windows: creation rules, lifecycle, database guards, audit", t_window_creation_rules_and_lifecycle),
    ("eligibility: review list, blockers, explicit confirmation, locks", t_eligibility_review_and_confirmation),
    ("application: eligible only, open window only, no duplicates, DB guard", t_application_rules),
    ("closing a window blocks new applications only", t_closed_window_blocks_new_applications_only),
    ("clearance templates: versions, scope, download", t_clearance_template_publish_versions_and_download),
    ("clearance: submit / return (remark) / resubmit / approve, full history kept", t_clearance_submit_return_resubmit_approve_with_full_history),
    ("clearance: approved cannot be replaced; only an admin reopens (remark); re-review required", t_approved_clearance_cannot_be_replaced_only_admin_reopens_with_remark),
    ("clearance reopened after payment: payment kept, confirmation blocked until re-approved", t_reopen_after_payment_confirmation_blocks_final_confirmation),
    ("documents: validation, private storage, cross-student isolation", t_document_validation_and_cross_student_isolation),
    ("database protects clearance/file history; status cannot be forged", t_database_protects_clearance_and_file_history),
    ("approval needs an active fee structure and is atomic", t_approval_needs_an_active_fee_structure_and_is_atomic),
    ("concurrent approvals issue exactly one obligation", t_concurrent_reviews_issue_one_obligation),
    ("admin/student route authorization", t_admin_authorization_and_cross_scope),
]

if __name__ == "__main__":
    entry("SAP admission + clearance", TESTS)
