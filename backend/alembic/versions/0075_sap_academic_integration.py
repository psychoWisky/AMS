"""SAP academic progression integration: AMS-semester mapping, standing snapshots, repeat placement, reopening of cancelled admissions

Revision ID: 0075_sap_academic_integration
Revises: 0074_result_versions

* `ams_sap_admission_windows.ams_semester_id` and `ams_sap_student_progression.ams_semester_id` (nullable FKs to `ams_semesters`): the EXPLICIT mapping between an AMS
  calendar semester and a SAP programme term. Existing rows stay NULL (nothing is guessed); an administrator maps them. A progression row is append-only, so the guard now
  also refuses any edit of the new column.
* `ams_sap_standing_checks` (append-only): the academic standing each eligibility decision, application, confirmation and placement relied on.
* `ams_sap_repeat_placements`: a Master's / PhD student placed to repeat a semester with a later batch (one ACTIVE placement per student). The student's own batch is untouched.
* progression cause `repeat_admission` (same-term readmission of a placed student).
* The admission guard `sap_admission_guard` is replaced so that (1) the student's batch must match the window OR the student has an active repeat placement for that window,
  and (2) a CANCELLED admission - like a rejected one - can be reopened, but only through a recorded reopening (`ams_sap_admission_reopenings`, whose check now also allows
  `previous_status = 'cancelled'`). `completed` stays terminal. A cancelled admission never has a confirmed payment, so no Finance clearance applies to it; the existing
  clearance rule for rejected/paid admissions is unchanged.

Upgrade: only adds nullable columns, two tables and relaxes a check / two guards. No row is modified.

Downgrade: REFUSES (RuntimeError, nothing changed) when it would lose or contradict history: a progression row with cause `repeat_admission` or a reopening of a CANCELLED admission
exists (the old schema can not hold them) - no override. It also refuses while any repeat placement, standing check or mapped `ams_semester_id` exists, unless
SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 (then those tables / columns are dropped). Otherwise it restores the previous guards and checks exactly.
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0075_sap_academic_integration"
down_revision: Union[str, None] = "0074_result_versions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD_CAUSES = "'import','admin_assign','admission','manual_promote','manual_demote','correction'"
_NEW_CAUSES = _OLD_CAUSES + ",'repeat_admission'"

# (old text, new text) applied to the LIVE function definitions; each `old` must occur exactly once or the migration refuses to continue.
_ADMISSION_GUARD = [
    ("OR p.batch_id <> w.batch_id OR uprog",
     "OR (p.batch_id <> w.batch_id AND NOT EXISTS (SELECT 1 FROM ams_sap_repeat_placements rp WHERE rp.student_id = NEW.student_id AND rp.window_id = NEW.window_id AND rp.status = 'placed')) OR uprog"),
    ("IF OLD.status IN ('completed', 'cancelled') AND NEW.status IS DISTINCT FROM OLD.status THEN", "IF OLD.status = 'completed' AND NEW.status IS DISTINCT FROM OLD.status THEN"),
    ("IF OLD.status = 'rejected' AND NEW.status IS DISTINCT FROM OLD.status THEN", "IF OLD.status IN ('rejected', 'cancelled') AND NEW.status IS DISTINCT FROM OLD.status THEN"),
    ("AND r.previous_status = 'rejected' AND r.new_status = NEW.status", "AND r.previous_status = OLD.status AND r.new_status = NEW.status"),
    ("RAISE EXCEPTION 'SAP integrity: rejected is a terminal admission status unless an administrator reopens it with a recorded reason'",
     "RAISE EXCEPTION 'SAP integrity: rejected / cancelled is a terminal admission status unless an administrator reopens it with a recorded reason'"),
    ("AND NOT (OLD.status = 'rejected' AND NEW.reopen_count = OLD.reopen_count + 1)", "AND NOT (OLD.status IN ('rejected', 'cancelled') AND NEW.reopen_count = OLD.reopen_count + 1)"),
]
_PROGRESSION_GUARD = [
    ("AND NEW.reason IS NOT DISTINCT FROM OLD.reason AND NEW.created_at = OLD.created_at)", "AND NEW.reason IS NOT DISTINCT FROM OLD.reason AND NEW.created_at = OLD.created_at AND NEW.ams_semester_id IS NOT DISTINCT FROM OLD.ams_semester_id)"),
]


def _redefine(conn, function: str, pairs, *, reverse: bool = False) -> None:
    defn = conn.exec_driver_sql(f"SELECT pg_get_functiondef('{function}'::regproc)").scalar()
    for old, new in pairs:
        a, b = (new, old) if reverse else (old, new)
        if defn.count(a) != 1:
            raise RuntimeError(f"Refusing to continue: the live definition of {function}() is not the expected one (missing: {a[:70]}...). Nothing was changed.")
        defn = defn.replace(a, b)
    conn.exec_driver_sql(defn)


def upgrade() -> None:
    conn = op.get_bind()
    for table in ("ams_sap_admission_windows", "ams_sap_student_progression"):
        op.add_column(table, sa.Column("ams_semester_id", UUID(as_uuid=True), sa.ForeignKey("ams_semesters.id", ondelete="RESTRICT"), nullable=True))
        op.create_index(f"ix_{table}_ams_semester_id", table, ["ams_semester_id"])
    op.drop_constraint("ck_sap_progression_cause", "ams_sap_student_progression", type_="check")
    op.create_check_constraint("ck_sap_progression_cause", "ams_sap_student_progression", f"cause IN ({_NEW_CAUSES})")
    op.drop_constraint("ck_sap_reopening_status", "ams_sap_admission_reopenings", type_="check")
    op.create_check_constraint("ck_sap_reopening_status", "ams_sap_admission_reopenings",
                               "previous_status IN ('rejected','cancelled') AND new_status IN ('applied','clearance_approved','awaiting_confirmation')")

    op.create_table(
        "ams_sap_standing_checks",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("student_id", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("window_id", UUID(as_uuid=True), sa.ForeignKey("ams_sap_admission_windows.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("admission_id", UUID(as_uuid=True), sa.ForeignKey("ams_sap_semester_admissions.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("stage", sa.String(20), nullable=False),
        sa.Column("basis", sa.String(30), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("allowed", sa.Boolean(), nullable=False),
        sa.Column("enforced", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("f_count", sa.Integer(), nullable=True),
        sa.Column("f_limit", sa.Integer(), nullable=True),
        sa.Column("term_sequence_no", sa.Integer(), nullable=True),
        sa.Column("ams_semester_id", UUID(as_uuid=True), nullable=True),
        sa.Column("result_id", UUID(as_uuid=True), nullable=True),
        sa.Column("result_version_id", UUID(as_uuid=True), nullable=True),
        sa.Column("result_version", sa.Integer(), nullable=True),
        sa.Column("withheld", sa.Boolean(), nullable=True),
        sa.Column("checked_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("stage IN ('eligibility','apply','confirm','placement')", name="ck_sap_standing_stage"),
        sa.CheckConstraint("basis IN ('standing','repeat_placement')", name="ck_sap_standing_basis"),
        sa.CheckConstraint("state IN ('proceed','repeat','unavailable','not_applicable')", name="ck_sap_standing_state"),
    )
    op.create_index("ix_ams_sap_standing_checks_student_id", "ams_sap_standing_checks", ["student_id"])
    op.create_index("ix_ams_sap_standing_checks_window_id", "ams_sap_standing_checks", ["window_id"])
    op.create_index("ix_ams_sap_standing_checks_admission_id", "ams_sap_standing_checks", ["admission_id"])
    op.create_index("ix_sap_standing_student_window", "ams_sap_standing_checks", ["student_id", "window_id", "checked_at"])
    conn.exec_driver_sql("CREATE TRIGGER trg_ams_sap_standing_checks_append_only BEFORE UPDATE OR DELETE ON ams_sap_standing_checks FOR EACH ROW EXECUTE FUNCTION sap_append_only()")
    conn.exec_driver_sql("CREATE TRIGGER trg_ams_sap_standing_checks_no_truncate BEFORE TRUNCATE ON ams_sap_standing_checks FOR EACH STATEMENT EXECUTE FUNCTION sap_append_only()")

    op.create_table(
        "ams_sap_repeat_placements",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("student_id", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("original_batch_id", UUID(as_uuid=True), sa.ForeignKey("ams_sap_batches.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("repeat_term_id", UUID(as_uuid=True), sa.ForeignKey("ams_sap_programme_terms.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("failed_ams_semester_id", UUID(as_uuid=True), sa.ForeignKey("ams_semesters.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("standing_check_id", UUID(as_uuid=True), sa.ForeignKey("ams_sap_standing_checks.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("target_batch_id", UUID(as_uuid=True), sa.ForeignKey("ams_sap_batches.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("window_id", UUID(as_uuid=True), sa.ForeignKey("ams_sap_admission_windows.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="placed"),
        sa.Column("remark", sa.Text(), nullable=False),
        sa.Column("placed_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("placed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("admission_id", UUID(as_uuid=True), sa.ForeignKey("ams_sap_semester_admissions.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("readmission_ams_semester_id", UUID(as_uuid=True), sa.ForeignKey("ams_semesters.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("readmitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_by", UUID(as_uuid=True), sa.ForeignKey("ams_users.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancel_remark", sa.Text(), nullable=True),
        sa.CheckConstraint("status IN ('placed','readmitted','cancelled')", name="ck_sap_repeat_status"),
        sa.CheckConstraint("btrim(remark) <> ''", name="ck_sap_repeat_remark"),
        sa.CheckConstraint("target_batch_id <> original_batch_id", name="ck_sap_repeat_batches_differ"),
    )
    op.create_index("ix_ams_sap_repeat_placements_student_id", "ams_sap_repeat_placements", ["student_id"])
    op.create_index("ix_ams_sap_repeat_placements_target_batch_id", "ams_sap_repeat_placements", ["target_batch_id"])
    op.create_index("ix_ams_sap_repeat_placements_window_id", "ams_sap_repeat_placements", ["window_id"])
    conn.exec_driver_sql("CREATE UNIQUE INDEX uq_sap_repeat_one_active ON ams_sap_repeat_placements (student_id) WHERE status = 'placed'")

    _redefine(conn, "sap_admission_guard", _ADMISSION_GUARD)
    _redefine(conn, "sap_progression_guard", _PROGRESSION_GUARD)


def downgrade() -> None:
    conn = op.get_bind()
    hard = conn.exec_driver_sql("SELECT count(*) FROM ams_sap_student_progression WHERE cause = 'repeat_admission'").scalar()
    hard2 = conn.exec_driver_sql("SELECT count(*) FROM ams_sap_admission_reopenings WHERE previous_status = 'cancelled'").scalar()
    if hard or hard2:
        raise RuntimeError(
            f"Refusing to downgrade: {hard} progression row(s) with cause 'repeat_admission' and {hard2} reopening(s) of a cancelled admission exist. Appended history can not be removed "
            "and the previous schema can not represent it. There is no override. Nothing was changed.")
    soft = {
        "repeat placements": conn.exec_driver_sql("SELECT count(*) FROM ams_sap_repeat_placements").scalar(),
        "standing checks": conn.exec_driver_sql("SELECT count(*) FROM ams_sap_standing_checks").scalar(),
        "mapped windows": conn.exec_driver_sql("SELECT count(*) FROM ams_sap_admission_windows WHERE ams_semester_id IS NOT NULL").scalar(),
        "mapped progression rows": conn.exec_driver_sql("SELECT count(*) FROM ams_sap_student_progression WHERE ams_semester_id IS NOT NULL").scalar(),
    }
    held = {k: v for k, v in soft.items() if v}
    if held and os.environ.get("SAP_ALLOW_DESTRUCTIVE_DOWNGRADE") != "1":
        raise RuntimeError(f"Refusing to downgrade: {held} would be lost. Nothing was changed. Set SAP_ALLOW_DESTRUCTIVE_DOWNGRADE=1 only if losing them is intended.")
    _redefine(conn, "sap_progression_guard", _PROGRESSION_GUARD, reverse=True)
    _redefine(conn, "sap_admission_guard", _ADMISSION_GUARD, reverse=True)
    conn.exec_driver_sql("DROP INDEX IF EXISTS uq_sap_repeat_one_active")
    for ix in ("ix_ams_sap_repeat_placements_window_id", "ix_ams_sap_repeat_placements_target_batch_id", "ix_ams_sap_repeat_placements_student_id"):
        op.drop_index(ix, table_name="ams_sap_repeat_placements")
    op.drop_table("ams_sap_repeat_placements")
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_standing_checks_no_truncate ON ams_sap_standing_checks")
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_standing_checks_append_only ON ams_sap_standing_checks")
    for ix in ("ix_sap_standing_student_window", "ix_ams_sap_standing_checks_admission_id", "ix_ams_sap_standing_checks_window_id", "ix_ams_sap_standing_checks_student_id"):
        op.drop_index(ix, table_name="ams_sap_standing_checks")
    op.drop_table("ams_sap_standing_checks")
    op.drop_constraint("ck_sap_reopening_status", "ams_sap_admission_reopenings", type_="check")
    op.create_check_constraint("ck_sap_reopening_status", "ams_sap_admission_reopenings",
                               "previous_status = 'rejected' AND new_status IN ('applied','clearance_approved','awaiting_confirmation')")
    op.drop_constraint("ck_sap_progression_cause", "ams_sap_student_progression", type_="check")
    op.create_check_constraint("ck_sap_progression_cause", "ams_sap_student_progression", f"cause IN ({_OLD_CAUSES})")
    for table in ("ams_sap_student_progression", "ams_sap_admission_windows"):
        op.drop_index(f"ix_{table}_ams_semester_id", table_name=table)
        op.drop_column(table, "ams_semester_id")
