"""Read-only DB probe for the browser run: prints one JSON object describing the seeded students' SAP state.
Usage: python -m tests.e2e.sap_probe <config.json>   (DATABASE_URL must be the disposable test database; anything else is refused)"""
import asyncio, json, sys, logging
from sqlalchemy import text
from app.core.config import settings
from app.db.base import AsyncSessionLocal, engine
from tests import sap_target_guard
sap_target_guard.assert_safe_target(settings.DATABASE_URL)
engine.echo = False
logging.disable(logging.CRITICAL)

async def main():
    ids = json.load(open(sys.argv[1]))
    out = {}
    async with AsyncSessionLocal() as db:
        for k in ("stud1", "stud2"):
            sid = ids[k + "_id"]
            q = lambda s: text(s)
            g = lambda s: db.execute(text(s), {"u": sid})
            out[k] = {
                "admission": (await g("select status from ams_sap_semester_admissions where student_id = :u")).scalar_one_or_none(),
                "term_seq": (await g("select t.sequence_no from ams_sap_student_progression p join ams_sap_programme_terms t on t.id=p.term_id where p.student_id=:u and p.is_current")).scalar_one_or_none(),
                "admission_progressions": (await g("select count(*) from ams_sap_student_progression where student_id=:u and cause='admission'")).scalar_one(),
                "clearance_decisions": [r[0] for r in (await g("select r.decision from ams_sap_clearance_reviews r join ams_sap_clearance_submissions s on s.id=r.submission_id join ams_sap_clearance_cases c on c.id=s.case_id join ams_sap_semester_admissions a on a.id=c.admission_id where a.student_id=:u order by r.seq")).all()],
                "clearance_versions": (await g("select count(*) from ams_sap_clearance_submissions s join ams_sap_clearance_cases c on c.id=s.case_id join ams_sap_semester_admissions a on a.id=c.admission_id where a.student_id=:u")).scalar_one(),
                "payments": [[r[0], r[1]] for r in (await g("select method, status from ams_sap_payments where student_id=:u order by created_at")).all()],
                "evidence": [[r[0], r[1]] for r in (await g("select e.version_no, coalesce(v.decision,'pending') from ams_sap_payment_evidence e left join ams_sap_payment_evidence_reviews v on v.evidence_id=e.id join ams_sap_payments p on p.id=e.payment_id where p.student_id=:u order by e.version_no")).all()],
                "confirmations": [r[0] for r in (await g("select basis from ams_sap_payment_confirmations c join ams_sap_payments p on p.id=c.payment_id where p.student_id=:u")).all()],
                "obligation": (await g("select status from ams_sap_fee_obligations where student_id=:u")).scalar_one_or_none(),
                "verifications": (await g("select count(*) from ams_sap_gateway_verifications v join ams_sap_payments p on p.id=v.payment_id where p.student_id=:u")).scalar_one(),
                "sessions_scope_sap_live": (await g("select count(*) from ams_refresh_tokens where user_id=:u and scope='sap' and not is_revoked")).scalar_one(),
            }
        out["audit_sap_actions"] = (await db.execute(text("select count(distinct action) from ams_audit_logs where action like 'sap.%'"))).scalar_one()
        out["sap_files_on_disk_rows"] = (await db.execute(text("select count(*) from ams_sap_files"))).scalar_one()
    print(json.dumps(out))

asyncio.run(main())
