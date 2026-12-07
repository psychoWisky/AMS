"""Withdrawn students (BUSINESS_LOGIC.md BG). `User.withdrawn_at` is the whole state: nothing is deleted or rewritten, so Restore just clears it.

* AMS sign-in is refused; SAP stays usable but read-only.
* One flush guard below refuses ANY change to a withdrawn student's AMS records, whichever module makes it.
* `drop_withdrawn` takes them out of the approval queues."""
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.models.user import User

AMS_LOGIN_BLOCKED = "Your admission has been withdrawn, so you cannot sign in to AMS. Please contact the Incharge Academic Cell."
FROZEN = "This student has been withdrawn. No requests, changes or approvals can be made."

# The user row itself (that is how one restores), SAP (finance/refunds go on; the student's own SAP writes are blocked at sign-in level),
# and class gradesheet rows (one withdrawn student must not stop the whole class's sheet; new sheets leave them out).
_NOT_GUARDED = ("ams_users", "ams_sap_", "ams_grade_entries")


def withdrawn_ids():
    return select(User.id).where(User.withdrawn_at.is_not(None))


def not_withdrawn(student_id_column):
    return student_id_column.not_in(withdrawn_ids())


async def drop_withdrawn(db, rows: list) -> list:
    """Queue rows carry `student_id` / `student.id` or `student_roll`; remove the withdrawn students' rows."""
    gone = (await db.execute(select(User.id, User.student_roll).where(User.withdrawn_at.is_not(None)))).all()
    if not gone:
        return rows
    ids, rolls = {str(i) for i, _ in gone}, {r for _, r in gone if r}
    return [r for r in rows if str(r.get("student_id") or (r.get("student") or {}).get("id")) not in ids
            and (r.get("student_roll") or r.get("roll_no")) not in rolls]


def _students_of(session: Session, obj, depth: int = 0) -> set:
    """The student(s) a row belongs to: its `student_id`, or its parents' (stage -> cycle -> thesis)."""
    table = obj.__table__
    if "student_id" in table.columns:
        return {getattr(obj, "student_id", None)}
    found: set = set()
    if depth >= 3:
        return found
    for fk in table.foreign_keys:
        target = fk.column.table
        if target.name == "ams_users" or target is table:
            continue
        value = getattr(obj, obj.__mapper__.get_property_by_column(fk.parent).key, None)
        mapper = next((m for m in obj.registry.mappers if m.local_table is target), None) if value else None
        parent = session.get(mapper.class_, value) if mapper else None
        if parent is not None:
            found |= _students_of(session, parent, depth + 1)
    return found


@event.listens_for(Session, "before_flush")
def _freeze_withdrawn(session: Session, flush_context, instances) -> None:
    changed = [o for o in (*session.new, *session.deleted, *(o for o in session.dirty if session.is_modified(o, include_collections=False)))
               if hasattr(o, "__table__") and not o.__table__.name.startswith(_NOT_GUARDED)]
    if not changed:
        return
    with session.no_autoflush:
        gone = set(session.execute(withdrawn_ids()).scalars())
        if gone and any(_students_of(session, o) & gone for o in changed):
            raise HTTPException(409, FROZEN)
