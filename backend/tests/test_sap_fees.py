"""SAP Phase 2, slice 4 — fee components, versioned fee structures, immutable fee obligation snapshots, full-payment-only.

Run:  cd backend && ./.venv/Scripts/python.exe -m tests.test_sap_fees"""
from tests.sap_harness import *  # noqa: F401,F403
from tests import sap_harness as H
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.sap import money as M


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


async def comp(a, code: str) -> str:
    r = await H.call("POST", "/sap/admin/fee-components", a, json={"code": f"ZZT{H.TAG}{code}".upper(), "name": f"ZZTEST {code}"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def t_money_rules_are_decimal_half_up():
    assert M.money("1234.567") == Decimal("1234.57") and M.money("0.005") == Decimal("0.01") and M.money(10) == Decimal("10.00")
    assert M.money(0.1) == Decimal("0.10") and M.total(["0.10", "0.20"]) == Decimal("0.30"), "no float drift"
    for bad in ("abc", "NaN", "Infinity", "", None, "1e99999999999"):
        try:
            M.money(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted {bad!r}")
    assert M.fmt("5") == "5.00"


async def t_components_validation():
    a = await H.admin_token()
    for bad in ("", "a", "lower", "has space", "x" * 41, "bad-dash"):
        r = await H.call("POST", "/sap/admin/fee-components", a, json={"code": bad, "name": "n"})
        assert r.status_code == 422 or (bad == "lower" and r.status_code in (201, 409)), (bad, r.status_code)
        if r.status_code == 201:                       # "lower" is normalised to upper case; keep test data removable
            await H.sql("delete from ams_sap_fee_components where id = :c", c=r.json()["id"])
    assert (await H.call("POST", "/sap/admin/fee-components", a, json={"code": f"ZZT{H.TAG}DUP", "name": ""})).status_code == 422
    c = await comp(a, "DUP")
    assert (await H.call("POST", "/sap/admin/fee-components", a, json={"code": f"ZZT{H.TAG}DUP", "name": "again"})).status_code == 409
    r = await H.call("PATCH", f"/sap/admin/fee-components/{c}", a, json={"is_active": False})
    assert r.status_code == 200 and r.json()["is_active"] is False
    sc = await H.scenario("fee_in", with_fee=False)
    r = await H.call("POST", "/sap/admin/fee-structures", a, json={"programme_id": str(H.W["prog"]), "calendar_id": str(sc["cal"]), "term_id": H.W["terms"][1], "lines": [{"component_id": c, "amount": "10"}]})
    assert r.status_code == 422, "an inactive component cannot be used"


async def t_structure_validation_activation_and_immutability():
    a = await H.admin_token()
    sc = await H.scenario("fee_v", with_fee=False)
    c1, c2 = await comp(a, "A"), await comp(a, "B")
    base = {"programme_id": str(H.W["prog"]), "calendar_id": str(sc["cal"]), "term_id": H.W["terms"][1]}
    for lines, why in (([{"component_id": c1, "amount": "-1"}], "negative"), ([{"component_id": c1, "amount": "x"}], "not a number"),
                       ([{"component_id": c1, "amount": "1"}, {"component_id": c1, "amount": "2"}], "duplicate component"), ([{"component_id": str(uuid.uuid4()), "amount": "1"}], "unknown component")):
        assert (await H.call("POST", "/sap/admin/fee-structures", a, json={**base, "lines": lines})).status_code == 422, why
    assert (await H.call("POST", "/sap/admin/fee-structures", a, json={**base, "lines": [{"component_id": c1, "amount": 10.5}]})).status_code == 422, "amounts are strings, never floats"
    assert (await H.call("POST", "/sap/admin/fee-structures", a, json={**base, "lines": []})).status_code == 422
    assert (await H.call("POST", "/sap/admin/fee-structures", a, json={**base, "lines": [{"component_id": c1, "amount": "1"}], "effective_from": "2099-02-01", "effective_to": "2099-01-01"})).status_code == 422
    other_prog_term = (await H.call("POST", "/sap/admin/programme-structures", a, json={"programme_id": str(H.W["prog_b"]), "name": "FB", "terms": [{"sequence_no": 1, "year_no": 1, "term_in_year": 1, "label": "b", "is_final": True}]})).json()["terms"][0]["id"]
    assert (await H.call("POST", "/sap/admin/fee-structures", a, json={**base, "term_id": other_prog_term, "lines": [{"component_id": c1, "amount": "1"}]})).status_code == 422, "term of another programme"
    # a zero-total structure can be drafted but never activated
    z = await H.call("POST", "/sap/admin/fee-structures", a, json={**base, "lines": [{"component_id": c1, "amount": "0.00"}]})
    assert z.status_code == 201
    r = await H.call("POST", f"/sap/admin/fee-structures/{z.json()['id']}/activate", a)
    assert r.status_code == 409 and "positive total" in r.text, r.text
    await H.call("PUT", f"/sap/admin/fee-structures/{z.json()['id']}/lines", a, json={"lines": [{"component_id": c1, "amount": "1200.50"}, {"component_id": c2, "amount": "800.505"}]})
    d = (await H.call("GET", f"/sap/admin/fee-structures/{z.json()['id']}", a)).json()
    assert d["total"] == "2001.01" and [l["amount"] for l in d["lines"]] == ["1200.50", "800.51"], d
    r = await H.call("POST", f"/sap/admin/fee-structures/{z.json()['id']}/activate", a)
    assert r.status_code == 200 and r.json()["status"] == "active"
    sid = z.json()["id"]
    assert (await H.call("PUT", f"/sap/admin/fee-structures/{sid}/lines", a, json={"lines": [{"component_id": c1, "amount": "1"}]})).status_code == 409
    await db_error("update ams_sap_fee_structure_lines set amount = 1 where structure_id = :s", "immutable", s=sid)
    await db_error("delete from ams_sap_fee_structure_lines where structure_id = :s", "immutable", s=sid)
    await db_error("insert into ams_sap_fee_structure_lines (structure_id, component_id, amount) values (:s, :c, 1)", "immutable", s=sid, c=await comp(a, "C"))
    await db_error("update ams_sap_fee_structures set effective_to = '2099-12-31' where id = :s", "immutable", s=sid)
    await db_error("update ams_sap_fee_structures set version = 7 where id = :s", "immutable", s=sid)
    await db_error("delete from ams_sap_fee_structures where id = :s", "draft", s=sid)
    # money columns are NUMERIC(12,2)
    assert await H.scalar("select data_type || numeric_precision::text || ',' || numeric_scale::text from information_schema.columns where table_name = 'ams_sap_fee_obligations' and column_name = 'total_amount'") == "numeric12,2"


async def t_new_version_supersedes_and_obligations_keep_their_snapshot():
    a = await H.admin_token()
    sc = await H.scenario("fee_snap", fee="10000.00")
    await H.to_payable(sc)
    before = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()["obligation"]
    assert before["total"] == "10000.00" and [(l["code"], l["amount"]) for l in before["lines"]] == [(f"ZZT{H.TAG}".upper(), "10000.00")]
    structs = (await H.call("GET", f"/sap/admin/fee-structures?programme_id={H.W['prog']}&status=active", a)).json()
    mine = next(s for s in structs if s["calendar_id"] == str(sc["cal"]))
    r = await H.call("POST", f"/sap/admin/fee-structures/{mine['id']}/new-version", a)
    assert r.status_code == 201 and r.json()["version"] == 2 and r.json()["status"] == "draft"
    v2 = r.json()["id"]
    await H.call("PUT", f"/sap/admin/fee-structures/{v2}/lines", a, json={"lines": [{"component_id": H.W["component"], "amount": "99999.00"}]})
    assert (await H.call("POST", f"/sap/admin/fee-structures/{v2}/activate", a)).status_code == 200
    st = {s["version"]: s["status"] for s in (await H.call("GET", f"/sap/admin/fee-structures?programme_id={H.W['prog']}", a)).json() if s["calendar_id"] == str(sc["cal"])}
    assert st == {1: "retired", 2: "active"}, st
    after = (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()["obligation"]
    assert after == before, "the new fee structure did not change the issued obligation"
    # obligation snapshot is immutable in the database
    ob = before["id"]
    await db_error("update ams_sap_fee_obligations set total_amount = 1 where id = :o", "immutable", o=ob)
    await db_error("update ams_sap_fee_obligations set structure_id = structure_id, currency = 'USD' where id = :o", "", o=ob)
    await db_error("delete from ams_sap_fee_obligations where id = :o", "cannot be deleted", o=ob)
    await db_error("update ams_sap_fee_obligation_lines set amount = 1 where obligation_id = :o", "append-only", o=ob)
    await db_error("delete from ams_sap_fee_obligation_lines where obligation_id = :o", "append-only", o=ob)
    await db_error("update ams_sap_fee_obligations set status = 'paid' where id = :o", "payment confirmation", o=ob)
    await db_error("update ams_sap_fee_obligations set status = 'issued' where id = :o and status = 'issued'", "") if False else None
    # a student's second admission in another scope is assessed with the structure applicable THEN
    sc2 = await H.scenario("fee_snap2", fee="5000.00")
    v = await H.to_payable(sc2)
    assert v["obligation"]["total"] == "5000.00"


async def t_batch_specific_and_effective_dates():
    a = await H.admin_token()
    sc = await H.scenario("fee_sel", with_fee=False)
    c = await comp(a, "S")
    mk = lambda **kw: H.call("POST", "/sap/admin/fee-structures", a, json={"programme_id": str(H.W["prog"]), "calendar_id": str(sc["cal"]), "term_id": H.W["terms"][1], **kw})  # noqa: E731
    gen = (await mk(lines=[{"component_id": c, "amount": "1000"}])).json()["id"]
    assert (await H.call("POST", f"/sap/admin/fee-structures/{gen}/activate", a)).status_code == 200
    spec = (await mk(batch_id=sc["batch"], lines=[{"component_id": c, "amount": "2000"}])).json()["id"]
    assert (await H.call("POST", f"/sap/admin/fee-structures/{spec}/activate", a)).status_code == 200, "a batch-specific structure coexists with the general one"
    v = await H.to_payable(sc)
    assert v["obligation"]["total"] == "2000.00", "the batch-specific structure wins"
    # effective dates: an expired structure is not applied
    sc2 = await H.scenario("fee_dt", with_fee=False)
    exp = (await H.call("POST", "/sap/admin/fee-structures", a, json={"programme_id": str(H.W["prog"]), "calendar_id": str(sc2["cal"]), "term_id": H.W["terms"][1],
                                                                       "effective_to": str(date.today() - timedelta(days=1)), "lines": [{"component_id": c, "amount": "1"}]})).json()["id"]
    assert (await H.call("POST", f"/sap/admin/fee-structures/{exp}/activate", a)).status_code == 200
    await H.apply(sc2)
    assert (await H.upload_clearance(sc2)).status_code == 201
    r = await H.approve_clearance(sc2)
    assert r.status_code == 409 and "fee structure" in r.text, "an expired structure does not apply"
    fut = (await H.call("POST", "/sap/admin/fee-structures", a, json={"programme_id": str(H.W["prog"]), "calendar_id": str(sc2["cal"]), "term_id": H.W["terms"][1],
                                                                       "effective_from": str(date.today() - timedelta(days=1)), "effective_to": str(date.today() + timedelta(days=1)),
                                                                       "batch_id": sc2["batch"], "lines": [{"component_id": c, "amount": "77"}]})).json()["id"]
    assert (await H.call("POST", f"/sap/admin/fee-structures/{fut}/activate", a)).status_code == 200
    assert (await H.approve_clearance(sc2)).status_code == 200
    assert (await H.call("GET", f"/sap/student/admissions/{sc2['admission']}", sc2["token"])).json()["obligation"]["total"] == "77.00"
    # one ACTIVE structure per scope: activating a second general one retires the first
    g2 = (await mk(lines=[{"component_id": c, "amount": "1100"}])).json()["id"]
    assert (await H.call("POST", f"/sap/admin/fee-structures/{g2}/activate", a)).status_code == 200
    assert await H.scalar("select status from ams_sap_fee_structures where id = :s", s=gen) == "retired"


async def t_full_payment_only_by_design():
    cols = await H.scalar("""select string_agg(table_name || '.' || column_name, ',') from information_schema.columns
        where table_name in ('ams_sap_fee_obligations','ams_sap_fee_obligation_lines','ams_sap_payments','ams_sap_payment_confirmations')
          and (column_name ~* 'partial|instal|balance|outstanding|amount_paid|amount_due|remaining')""")
    assert cols is None, f"partial-payment columns exist: {cols}"
    sc = await H.scenario("fee_full")
    await H.to_payable(sc)
    p = (await H.start_offline(sc)).json()
    assert p["amount"] == (await H.call("GET", f"/sap/student/admissions/{sc['admission']}", sc["token"])).json()["obligation"]["total"], "the payment is always for the FULL obligation"
    # no endpoint accepts an amount from the student; extra fields are ignored/refused
    r = await H.call("POST", f"/sap/student/obligations/{sc['obligation']}/payments/offline", sc["token"], json={"amount": "1.00"}, headers={"Idempotency-Key": uuid.uuid4().hex})
    assert r.status_code in (201, 409, 422)
    # the database insists on the full amount and a single open payment
    await db_error("""insert into ams_sap_payments (obligation_id, student_id, method, status, merchant_order_ref, idempotency_key, amount)
                      select id, student_id, 'offline', 'awaiting_evidence', 'OFF-x1', 'k1k1k1k1k1', 1.00 from ams_sap_fee_obligations where id = :o""", "full amount", o=sc["obligation"])
    await db_error("""insert into ams_sap_payments (obligation_id, student_id, method, status, merchant_order_ref, idempotency_key, amount)
                      select id, student_id, 'offline', 'awaiting_evidence', 'OFF-x2', 'k2k2k2k2k2', total_amount from ams_sap_fee_obligations where id = :o""", "uq_sap_payment_one_open", o=sc["obligation"])


TESTS = [
    ("money: Decimal, half-up, no float drift, rejects garbage", t_money_rules_are_decimal_half_up),
    ("components: validation, uniqueness, inactive cannot be used", t_components_validation),
    ("fee structures: validation, activation, immutability (API + DB)", t_structure_validation_activation_and_immutability),
    ("new version supersedes; issued obligations keep an immutable snapshot", t_new_version_supersedes_and_obligations_keep_their_snapshot),
    ("batch-specific structure wins; effective dates; one active per scope", t_batch_specific_and_effective_dates),
    ("full payment only: no partial columns, full amount, single open payment", t_full_payment_only_by_design),
]

if __name__ == "__main__":
    entry("SAP fees", TESTS)
