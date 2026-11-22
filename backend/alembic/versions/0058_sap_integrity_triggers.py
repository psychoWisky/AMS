"""SAP Phase 2, slice 6: integrity triggers and cross-table guards

Revision ID: 0058_sap_integrity_triggers
Revises: 0057_sap_payments_core
Create Date: 2026-11-20

The database-level backstop behind the application services. No table is created or altered: only functions and triggers.

  * APPEND-ONLY / IMMUTABLE records (UPDATE/DELETE/TRUNCATE rejected): files, clearance submissions + reviews, payment status history,
    gateway verifications, payment evidence + evidence reviews, payment confirmations, fee obligation lines. Payment EVENTS may only have
    their `outcome`/`processed_at`/`payment_id` filled in once. Progression rows may only be CLOSED. Profiles' batch/structure only
    change inside an explicit two-person correction (session setting `sap.allow_profile_update`).
  * VERSIONING: programme/fee structures are immutable once active (draft -> active -> retired only; terms/lines only change while the
    structure is a draft, a term LABEL excepted).
  * STATE RULES: payment status transitions, terminal admission/payment states, obligation `paid` only with a confirmation,
    admission `completed` only with a paid obligation, a confirmed payment and an approved clearance (latest submission, latest review).
  * CROSS-TABLE: profile programme = batch programme = structure programme = AMS `User.program_id`; progression term belongs to the
    student's structure; payment amount/currency/student equal the obligation's (full payment only); a confirmation requires a
    confirmed payment (deferred to COMMIT) backed by an accepted gateway verification or accepted offline evidence of THAT payment.
  * SIMULATOR: a simulated payment (or its confirmation) is rejected when the session setting `sap.environment` is 'production'
    (the application sets it on every connection from `ENVIRONMENT`; application startup also refuses the simulator in production).

Maintenance bypass: deletes (and, for one purpose only, nulling a progression row's `admission_id` to break the progression/admission FK cycle) are allowed only inside a transaction that ran `SET LOCAL sap.allow_purge = 'on'` — used by
test teardown and the production cleanup script, which are explicit, deliberate operations. Application code never sets it.

Downgrade removes the functions and triggers (and with them the protections); it does not touch data.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "0058_sap_integrity_triggers"
down_revision: Union[str, None] = "0057_sap_payments_core"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_ERR = "USING ERRCODE = '23000'"

_FUNCTIONS = [
# ── helpers ───────────────────────────────────────────────────────────────────────────────────────────────────────────
"""CREATE OR REPLACE FUNCTION sap_purge_allowed() RETURNS boolean LANGUAGE sql STABLE AS
$$ SELECT COALESCE(current_setting('sap.allow_purge', true), '') = 'on' $$""",

# ── append-only ───────────────────────────────────────────────────────────────────────────────────────────────────────
"""CREATE OR REPLACE FUNCTION sap_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' AND sap_purge_allowed() THEN RETURN OLD; END IF;
  IF TG_OP = 'TRUNCATE' AND sap_purge_allowed() THEN RETURN NULL; END IF;
  RAISE EXCEPTION 'SAP integrity: % on % is not allowed (append-only record)', TG_OP, TG_TABLE_NAME USING ERRCODE = '23000';
END $$""",

"""CREATE OR REPLACE FUNCTION sap_event_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: payment events cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF NEW.id IS DISTINCT FROM OLD.id OR NEW.gateway_code IS DISTINCT FROM OLD.gateway_code OR NEW.source IS DISTINCT FROM OLD.source
     OR NEW.event_kind IS DISTINCT FROM OLD.event_kind OR NEW.merchant_order_ref IS DISTINCT FROM OLD.merchant_order_ref
     OR NEW.sanitized_payload IS DISTINCT FROM OLD.sanitized_payload OR NEW.raw_body_sha256 IS DISTINCT FROM OLD.raw_body_sha256
     OR NEW.signature_state IS DISTINCT FROM OLD.signature_state OR NEW.dedupe_key IS DISTINCT FROM OLD.dedupe_key
     OR NEW.received_at IS DISTINCT FROM OLD.received_at THEN
    RAISE EXCEPTION 'SAP integrity: a payment event is immutable (only its outcome may be recorded, once)' USING ERRCODE = '23000';
  END IF;
  IF OLD.outcome IS NOT NULL AND (NEW.outcome IS DISTINCT FROM OLD.outcome OR NEW.processed_at IS DISTINCT FROM OLD.processed_at) THEN
    RAISE EXCEPTION 'SAP integrity: the outcome of a payment event is recorded once' USING ERRCODE = '23000';
  END IF;
  IF OLD.payment_id IS NOT NULL AND NEW.payment_id IS DISTINCT FROM OLD.payment_id THEN
    RAISE EXCEPTION 'SAP integrity: a payment event cannot be re-linked' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$""",

# ── foundations ───────────────────────────────────────────────────────────────────────────────────────────────────────
"""CREATE OR REPLACE FUNCTION sap_batch_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: a batch cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF NEW.programme_id IS DISTINCT FROM OLD.programme_id OR NEW.admission_calendar_id IS DISTINCT FROM OLD.admission_calendar_id THEN
    RAISE EXCEPTION 'SAP integrity: a batch''s programme and admission calendar are immutable' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$""",

"""CREATE OR REPLACE FUNCTION sap_structure_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE n int; mx int;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.status = 'draft' OR sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: only a draft structure can be deleted' USING ERRCODE = '23000';
  END IF;
  IF NEW.programme_id IS DISTINCT FROM OLD.programme_id OR NEW.name IS DISTINCT FROM OLD.name OR NEW.version IS DISTINCT FROM OLD.version THEN
    RAISE EXCEPTION 'SAP integrity: a structure''s programme, name and version are immutable (clone it into a new version)' USING ERRCODE = '23000';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    IF (OLD.status || '>' || NEW.status) NOT IN ('draft>active', 'draft>retired', 'active>retired') THEN
      RAISE EXCEPTION 'SAP integrity: invalid structure status change % -> %', OLD.status, NEW.status USING ERRCODE = '23000';
    END IF;
    IF NEW.status = 'active' THEN
      SELECT count(*), COALESCE(max(sequence_no), 0) INTO n, mx FROM ams_sap_programme_terms WHERE structure_id = NEW.id;
      IF n = 0 OR mx <> n OR NOT EXISTS (SELECT 1 FROM ams_sap_programme_terms WHERE structure_id = NEW.id AND is_final AND sequence_no = mx) THEN
        RAISE EXCEPTION 'SAP integrity: an active structure needs contiguous terms 1..n with the last one final' USING ERRCODE = '23000';
      END IF;
    END IF;
  END IF;
  RETURN NEW;
END $$""",

"""CREATE OR REPLACE FUNCTION sap_term_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE st text; sid uuid;
BEGIN
  IF TG_OP = 'DELETE' THEN sid := OLD.structure_id; ELSE sid := NEW.structure_id; END IF;
  IF TG_OP = 'DELETE' AND sap_purge_allowed() THEN RETURN OLD; END IF;
  SELECT status INTO st FROM ams_sap_programme_structures WHERE id = sid;
  IF st IS NULL AND TG_OP = 'DELETE' THEN RETURN OLD; END IF;            -- cascade from an already deleted draft structure
  IF st = 'draft' THEN
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
  END IF;
  IF TG_OP = 'UPDATE' AND NEW.structure_id = OLD.structure_id AND NEW.sequence_no = OLD.sequence_no AND NEW.year_no = OLD.year_no
     AND NEW.term_in_year = OLD.term_in_year AND NEW.duration_months IS NOT DISTINCT FROM OLD.duration_months AND NEW.is_final = OLD.is_final THEN
    RETURN NEW;                                                           -- label-only edit of a non-draft structure
  END IF;
  RAISE EXCEPTION 'SAP integrity: the terms of a non-draft structure are immutable (clone it into a new version)' USING ERRCODE = '23000';
END $$""",

"""CREATE OR REPLACE FUNCTION sap_profile_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE bprog uuid; sprog uuid; sstat text; uprog uuid;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: a student profile cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF TG_OP = 'UPDATE' THEN
    IF NEW.student_id IS DISTINCT FROM OLD.student_id OR NEW.programme_id IS DISTINCT FROM OLD.programme_id OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
      RAISE EXCEPTION 'SAP integrity: a profile''s student and programme are immutable' USING ERRCODE = '23000';
    END IF;
    IF NEW.batch_id IS NOT DISTINCT FROM OLD.batch_id AND NEW.structure_id IS NOT DISTINCT FROM OLD.structure_id THEN RETURN NEW; END IF;
    IF COALESCE(current_setting('sap.allow_profile_update', true), '') <> 'on' THEN
      RAISE EXCEPTION 'SAP integrity: the original batch/structure changes only through an approved correction' USING ERRCODE = '23000';
    END IF;
  END IF;
  SELECT programme_id INTO bprog FROM ams_sap_batches WHERE id = NEW.batch_id;
  SELECT programme_id, status INTO sprog, sstat FROM ams_sap_programme_structures WHERE id = NEW.structure_id;
  SELECT program_id INTO uprog FROM ams_users WHERE id = NEW.student_id;
  IF bprog IS DISTINCT FROM NEW.programme_id OR sprog IS DISTINCT FROM NEW.programme_id THEN
    RAISE EXCEPTION 'SAP integrity: batch and structure must belong to the profile''s programme' USING ERRCODE = '23000';
  END IF;
  IF TG_OP = 'INSERT' AND (sstat <> 'active' OR uprog IS DISTINCT FROM NEW.programme_id) THEN
    RAISE EXCEPTION 'SAP integrity: the structure must be active and the student''s AMS programme must match' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$""",

"""CREATE OR REPLACE FUNCTION sap_progression_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE tstruct uuid; pstruct uuid;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: progression history cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF TG_OP = 'INSERT' THEN
    SELECT structure_id INTO tstruct FROM ams_sap_programme_terms WHERE id = NEW.term_id;
    SELECT structure_id INTO pstruct FROM ams_sap_student_profiles WHERE student_id = NEW.student_id;
    IF pstruct IS NULL OR tstruct IS DISTINCT FROM pstruct THEN
      RAISE EXCEPTION 'SAP integrity: the term must belong to the student''s structure (and the student needs a profile)' USING ERRCODE = '23000';
    END IF;
    RETURN NEW;
  END IF;
  IF sap_purge_allowed() AND NEW.admission_id IS NULL AND OLD.admission_id IS NOT NULL AND NEW.is_current = OLD.is_current AND NEW.effective_to IS NOT DISTINCT FROM OLD.effective_to
     AND NEW.id = OLD.id AND NEW.student_id = OLD.student_id AND NEW.term_id = OLD.term_id AND NEW.state = OLD.state AND NEW.cause = OLD.cause THEN
    RETURN NEW;      -- maintenance only: breaks the progression <-> admission reference cycle so a full purge can delete both
  END IF;
  IF NOT (OLD.is_current AND NEW.is_current = false AND NEW.effective_to IS NOT NULL AND NEW.id = OLD.id AND NEW.student_id = OLD.student_id
          AND NEW.term_id = OLD.term_id AND NEW.state = OLD.state AND NEW.effective_from = OLD.effective_from AND NEW.cause = OLD.cause
          AND NEW.admission_id IS NOT DISTINCT FROM OLD.admission_id AND NEW.changed_by IS NOT DISTINCT FROM OLD.changed_by
          AND NEW.reason IS NOT DISTINCT FROM OLD.reason AND NEW.created_at = OLD.created_at) THEN
    RAISE EXCEPTION 'SAP integrity: a progression row can only be closed, never edited' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$""",

"""CREATE OR REPLACE FUNCTION sap_correction_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: batch corrections cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF NEW.student_id IS DISTINCT FROM OLD.student_id OR NEW.from_batch_id IS DISTINCT FROM OLD.from_batch_id OR NEW.to_batch_id IS DISTINCT FROM OLD.to_batch_id
     OR NEW.reason IS DISTINCT FROM OLD.reason OR NEW.requested_by IS DISTINCT FROM OLD.requested_by OR NEW.requested_at IS DISTINCT FROM OLD.requested_at THEN
    RAISE EXCEPTION 'SAP integrity: a batch correction request is immutable' USING ERRCODE = '23000';
  END IF;
  IF OLD.status <> 'pending' AND NEW.status IS DISTINCT FROM OLD.status THEN
    RAISE EXCEPTION 'SAP integrity: a decided batch correction is final' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$""",

# ── windows and admissions ────────────────────────────────────────────────────────────────────────────────────────────
"""CREATE OR REPLACE FUNCTION sap_window_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: an admission window cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF NEW.college_id IS DISTINCT FROM OLD.college_id OR NEW.programme_id IS DISTINCT FROM OLD.programme_id OR NEW.calendar_id IS DISTINCT FROM OLD.calendar_id
     OR NEW.batch_id IS DISTINCT FROM OLD.batch_id OR NEW.target_term_id IS DISTINCT FROM OLD.target_term_id THEN
    RAISE EXCEPTION 'SAP integrity: a window''s scope is immutable' USING ERRCODE = '23000';
  END IF;
  IF NEW.status = 'draft' AND OLD.status <> 'draft' THEN
    RAISE EXCEPTION 'SAP integrity: a window cannot return to draft' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$""",

"""CREATE OR REPLACE FUNCTION sap_admission_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE w record; p record; cur record; ob record; d text; uprog uuid;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: an admission cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF TG_OP = 'INSERT' THEN
    SELECT * INTO w FROM ams_sap_admission_windows WHERE id = NEW.window_id;
    SELECT * INTO p FROM ams_sap_student_profiles WHERE student_id = NEW.student_id;
    SELECT * INTO cur FROM ams_sap_student_progression WHERE id = NEW.from_progression_id;
    SELECT program_id INTO uprog FROM ams_users WHERE id = NEW.student_id;
    IF p.student_id IS NULL OR p.programme_id <> w.programme_id OR p.batch_id <> w.batch_id OR uprog IS DISTINCT FROM w.programme_id THEN
      RAISE EXCEPTION 'SAP integrity: the student''s programme and batch must match the window' USING ERRCODE = '23000';
    END IF;
    IF NEW.target_term_id <> w.target_term_id OR NEW.calendar_id <> w.calendar_id THEN
      RAISE EXCEPTION 'SAP integrity: the admission must target the window''s term and calendar' USING ERRCODE = '23000';
    END IF;
    IF cur.student_id IS DISTINCT FROM NEW.student_id OR NOT cur.is_current THEN
      RAISE EXCEPTION 'SAP integrity: the admission must start from the student''s current progression' USING ERRCODE = '23000';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.student_id IS DISTINCT FROM OLD.student_id OR NEW.window_id IS DISTINCT FROM OLD.window_id OR NEW.target_term_id IS DISTINCT FROM OLD.target_term_id
     OR NEW.calendar_id IS DISTINCT FROM OLD.calendar_id OR NEW.from_progression_id IS DISTINCT FROM OLD.from_progression_id THEN
    RAISE EXCEPTION 'SAP integrity: an admission''s student, window, term and starting progression are immutable' USING ERRCODE = '23000';
  END IF;
  IF OLD.status IN ('completed', 'rejected', 'cancelled') AND NEW.status IS DISTINCT FROM OLD.status THEN
    RAISE EXCEPTION 'SAP integrity: % is a terminal admission status', OLD.status USING ERRCODE = '23000';
  END IF;
  IF NEW.status = 'completed' AND OLD.status IS DISTINCT FROM 'completed' THEN
    IF OLD.status NOT IN ('awaiting_confirmation', 'needs_review') OR NEW.completed_progression_id IS NULL OR NEW.confirmed_by IS NULL THEN
      RAISE EXCEPTION 'SAP integrity: an admission is completed only from awaiting_confirmation by a confirming administrator' USING ERRCODE = '23000';
    END IF;
    SELECT * INTO ob FROM ams_sap_fee_obligations WHERE admission_id = NEW.id AND status <> 'cancelled';
    IF ob.id IS NULL OR ob.status <> 'paid' OR NOT EXISTS (
         SELECT 1 FROM ams_sap_payment_confirmations c JOIN ams_sap_payments pay ON pay.id = c.payment_id
          WHERE c.obligation_id = ob.id AND pay.status = 'confirmed' AND pay.amount = ob.total_amount AND pay.currency = ob.currency) THEN
      RAISE EXCEPTION 'SAP integrity: an admission needs a paid obligation backed by a confirmed payment' USING ERRCODE = '23000';
    END IF;
    SELECT r.decision INTO d FROM ams_sap_clearance_cases c
      JOIN ams_sap_clearance_submissions s ON s.case_id = c.id
      JOIN ams_sap_clearance_reviews r ON r.submission_id = s.id
     WHERE c.admission_id = NEW.id AND s.version_no = (SELECT max(version_no) FROM ams_sap_clearance_submissions WHERE case_id = c.id)
     ORDER BY r.seq DESC LIMIT 1;
    IF d IS DISTINCT FROM 'approved' THEN
      RAISE EXCEPTION 'SAP integrity: an admission needs an approved latest clearance submission' USING ERRCODE = '23000';
    END IF;
  END IF;
  RETURN NEW;
END $$""",

# ── files / templates / clearance case ────────────────────────────────────────────────────────────────────────────────
"""CREATE OR REPLACE FUNCTION sap_template_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: clearance form templates are retained' USING ERRCODE = '23000';
  END IF;
  IF NEW.window_id IS DISTINCT FROM OLD.window_id OR NEW.version IS DISTINCT FROM OLD.version OR NEW.file_id IS DISTINCT FROM OLD.file_id
     OR NEW.published_by IS DISTINCT FROM OLD.published_by OR NEW.published_at IS DISTINCT FROM OLD.published_at THEN
    RAISE EXCEPTION 'SAP integrity: a published template version is immutable (only its active flag may change)' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$""",

"""CREATE OR REPLACE FUNCTION sap_case_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: a clearance case cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF NEW.admission_id IS DISTINCT FROM OLD.admission_id THEN
    RAISE EXCEPTION 'SAP integrity: a clearance case belongs to one admission' USING ERRCODE = '23000';
  END IF;
  RETURN NEW;
END $$""",

# ── fees ──────────────────────────────────────────────────────────────────────────────────────────────────────────────
"""CREATE OR REPLACE FUNCTION sap_fee_structure_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE n int; tot numeric;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF OLD.status = 'draft' OR sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: only a draft fee structure can be deleted' USING ERRCODE = '23000';
  END IF;
  IF NEW.programme_id IS DISTINCT FROM OLD.programme_id OR NEW.calendar_id IS DISTINCT FROM OLD.calendar_id OR NEW.term_id IS DISTINCT FROM OLD.term_id
     OR NEW.batch_id IS DISTINCT FROM OLD.batch_id OR NEW.version IS DISTINCT FROM OLD.version OR NEW.currency IS DISTINCT FROM OLD.currency THEN
    RAISE EXCEPTION 'SAP integrity: a fee structure''s scope and version are immutable (create a new version)' USING ERRCODE = '23000';
  END IF;
  IF OLD.status <> 'draft' AND (NEW.effective_from IS DISTINCT FROM OLD.effective_from OR NEW.effective_to IS DISTINCT FROM OLD.effective_to) THEN
    RAISE EXCEPTION 'SAP integrity: an activated fee structure is immutable' USING ERRCODE = '23000';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    IF (OLD.status || '>' || NEW.status) NOT IN ('draft>active', 'draft>retired', 'active>retired') THEN
      RAISE EXCEPTION 'SAP integrity: invalid fee structure status change % -> %', OLD.status, NEW.status USING ERRCODE = '23000';
    END IF;
    IF NEW.status = 'active' THEN
      SELECT count(*), COALESCE(sum(amount), 0) INTO n, tot FROM ams_sap_fee_structure_lines WHERE structure_id = NEW.id;
      IF n = 0 OR tot <= 0 THEN
        RAISE EXCEPTION 'SAP integrity: an active fee structure needs at least one line and a positive total' USING ERRCODE = '23000';
      END IF;
    END IF;
  END IF;
  RETURN NEW;
END $$""",

"""CREATE OR REPLACE FUNCTION sap_fee_line_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE st text; sid uuid;
BEGIN
  IF TG_OP = 'DELETE' THEN sid := OLD.structure_id; ELSE sid := NEW.structure_id; END IF;
  IF TG_OP = 'DELETE' AND sap_purge_allowed() THEN RETURN OLD; END IF;
  SELECT status INTO st FROM ams_sap_fee_structures WHERE id = sid;
  IF st IS NULL AND TG_OP = 'DELETE' THEN RETURN OLD; END IF;
  IF st = 'draft' THEN
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
  END IF;
  RAISE EXCEPTION 'SAP integrity: the lines of a non-draft fee structure are immutable' USING ERRCODE = '23000';
END $$""",

"""CREATE OR REPLACE FUNCTION sap_obligation_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: a fee obligation cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF NEW.student_id IS DISTINCT FROM OLD.student_id OR NEW.admission_id IS DISTINCT FROM OLD.admission_id OR NEW.structure_id IS DISTINCT FROM OLD.structure_id
     OR NEW.currency IS DISTINCT FROM OLD.currency OR NEW.total_amount IS DISTINCT FROM OLD.total_amount OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
    RAISE EXCEPTION 'SAP integrity: a fee obligation snapshot is immutable' USING ERRCODE = '23000';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    IF (OLD.status || '>' || NEW.status) NOT IN ('issued>paid', 'issued>cancelled') THEN
      RAISE EXCEPTION 'SAP integrity: invalid obligation status change % -> %', OLD.status, NEW.status USING ERRCODE = '23000';
    END IF;
    IF NEW.status = 'paid' AND NOT EXISTS (SELECT 1 FROM ams_sap_payment_confirmations WHERE obligation_id = NEW.id) THEN
      RAISE EXCEPTION 'SAP integrity: an obligation is paid only by an administrator''s payment confirmation' USING ERRCODE = '23000';
    END IF;
    IF NEW.status = 'cancelled' AND EXISTS (SELECT 1 FROM ams_sap_payments WHERE obligation_id = NEW.id
         AND status IN ('created','initiated','pending','gateway_verified','awaiting_evidence','awaiting_offline_review','confirmed','needs_review')) THEN
      RAISE EXCEPTION 'SAP integrity: an obligation with live or confirmed payments cannot be cancelled' USING ERRCODE = '23000';
    END IF;
  END IF;
  RETURN NEW;
END $$""",

# ── payments ──────────────────────────────────────────────────────────────────────────────────────────────────────────
"""CREATE OR REPLACE FUNCTION sap_payment_guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ob record;
BEGIN
  IF TG_OP = 'DELETE' THEN
    IF sap_purge_allowed() THEN RETURN OLD; END IF;
    RAISE EXCEPTION 'SAP integrity: a payment cannot be deleted' USING ERRCODE = '23000';
  END IF;
  IF TG_OP = 'INSERT' THEN
    IF NEW.is_simulated AND COALESCE(current_setting('sap.environment', true), '') = 'production' THEN
      RAISE EXCEPTION 'SAP integrity: simulated payments are not allowed in production' USING ERRCODE = '23000';
    END IF;
    SELECT * INTO ob FROM ams_sap_fee_obligations WHERE id = NEW.obligation_id;
    IF ob.id IS NULL OR ob.status <> 'issued' OR ob.student_id <> NEW.student_id OR ob.total_amount <> NEW.amount OR ob.currency <> NEW.currency THEN
      RAISE EXCEPTION 'SAP integrity: a payment must be for the full amount of its student''s issued obligation' USING ERRCODE = '23000';
    END IF;
    IF NEW.status NOT IN ('created', 'awaiting_evidence') OR (NEW.method = 'online') <> (NEW.status = 'created') THEN
      RAISE EXCEPTION 'SAP integrity: a payment starts as created (online) or awaiting_evidence (offline)' USING ERRCODE = '23000';
    END IF;
    RETURN NEW;
  END IF;
  IF NEW.obligation_id IS DISTINCT FROM OLD.obligation_id OR NEW.student_id IS DISTINCT FROM OLD.student_id OR NEW.method IS DISTINCT FROM OLD.method
     OR NEW.gateway_code IS DISTINCT FROM OLD.gateway_code OR NEW.is_simulated IS DISTINCT FROM OLD.is_simulated
     OR NEW.merchant_order_ref IS DISTINCT FROM OLD.merchant_order_ref OR NEW.amount IS DISTINCT FROM OLD.amount
     OR NEW.currency IS DISTINCT FROM OLD.currency OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key THEN
    RAISE EXCEPTION 'SAP integrity: a payment''s identity, amount and currency are immutable' USING ERRCODE = '23000';
  END IF;
  IF OLD.gateway_txn_ref IS NOT NULL AND NEW.gateway_txn_ref IS DISTINCT FROM OLD.gateway_txn_ref THEN
    RAISE EXCEPTION 'SAP integrity: the gateway transaction reference is recorded once' USING ERRCODE = '23000';
  END IF;
  IF NEW.status IS DISTINCT FROM OLD.status THEN
    IF (OLD.status || '>' || NEW.status) NOT IN (
        'created>initiated', 'created>cancelled', 'created>failed',
        'initiated>pending', 'initiated>gateway_verified', 'initiated>failed', 'initiated>cancelled', 'initiated>expired', 'initiated>needs_review',
        'pending>gateway_verified', 'pending>failed', 'pending>cancelled', 'pending>expired', 'pending>needs_review',
        'gateway_verified>confirmed', 'gateway_verified>needs_review',
        'awaiting_evidence>awaiting_offline_review', 'awaiting_evidence>cancelled', 'awaiting_evidence>expired',
        'awaiting_offline_review>awaiting_evidence', 'awaiting_offline_review>confirmed', 'awaiting_offline_review>rejected',
        'failed>needs_review', 'cancelled>needs_review', 'expired>needs_review',
        'needs_review>gateway_verified', 'needs_review>failed', 'needs_review>cancelled', 'needs_review>rejected') THEN
      RAISE EXCEPTION 'SAP integrity: invalid payment status change % -> %', OLD.status, NEW.status USING ERRCODE = '23000';
    END IF;
  END IF;
  RETURN NEW;
END $$""",

"""CREATE OR REPLACE FUNCTION sap_payment_confirmed_check() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.status = 'confirmed' AND NOT EXISTS (SELECT 1 FROM ams_sap_payment_confirmations WHERE payment_id = NEW.id) THEN
    RAISE EXCEPTION 'SAP integrity: a payment is confirmed only through an administrator confirmation record' USING ERRCODE = '23000';
  END IF;
  RETURN NULL;
END $$""",

"""CREATE OR REPLACE FUNCTION sap_confirmation_check() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE pay record; ob record; ok boolean;
BEGIN
  SELECT * INTO pay FROM ams_sap_payments WHERE id = NEW.payment_id;
  SELECT * INTO ob FROM ams_sap_fee_obligations WHERE id = NEW.obligation_id;
  IF pay.is_simulated AND COALESCE(current_setting('sap.environment', true), '') = 'production' THEN
    RAISE EXCEPTION 'SAP integrity: a simulated payment cannot be confirmed in production' USING ERRCODE = '23000';
  END IF;
  IF pay.status <> 'confirmed' OR pay.obligation_id <> NEW.obligation_id OR pay.amount <> ob.total_amount OR pay.currency <> ob.currency THEN
    RAISE EXCEPTION 'SAP integrity: a confirmation needs a confirmed payment for the full amount of its obligation' USING ERRCODE = '23000';
  END IF;
  IF NEW.basis = 'gateway_verification' THEN
    SELECT EXISTS (SELECT 1 FROM ams_sap_gateway_verifications v WHERE v.id = NEW.verification_id AND v.payment_id = NEW.payment_id AND v.outcome = 'accepted') INTO ok;
    IF pay.method <> 'online' OR NOT ok THEN
      RAISE EXCEPTION 'SAP integrity: an online confirmation needs an accepted gateway verification of the same payment' USING ERRCODE = '23000';
    END IF;
  ELSE
    SELECT EXISTS (SELECT 1 FROM ams_sap_payment_evidence e JOIN ams_sap_payment_evidence_reviews r ON r.evidence_id = e.id
                    WHERE e.id = NEW.evidence_id AND e.payment_id = NEW.payment_id AND r.decision = 'accepted') INTO ok;
    IF pay.method <> 'offline' OR NOT ok THEN
      RAISE EXCEPTION 'SAP integrity: an offline confirmation needs accepted evidence of the same payment' USING ERRCODE = '23000';
    END IF;
  END IF;
  RETURN NULL;
END $$""",
]


def _trg(name, table, when, func, scope="ROW"):
    return f"CREATE TRIGGER {name} {when} ON {table} FOR EACH {scope} EXECUTE FUNCTION {func}()"


_APPEND_ONLY = (
    "ams_sap_files", "ams_sap_clearance_submissions", "ams_sap_clearance_reviews", "ams_sap_payment_status_history",
    "ams_sap_gateway_verifications", "ams_sap_payment_evidence", "ams_sap_payment_evidence_reviews",
    "ams_sap_payment_confirmations", "ams_sap_fee_obligation_lines",
)
_GUARDED = (  # (table, function, events)
    ("ams_sap_batches", "sap_batch_guard", "UPDATE OR DELETE"),
    ("ams_sap_programme_structures", "sap_structure_guard", "UPDATE OR DELETE"),
    ("ams_sap_programme_terms", "sap_term_guard", "INSERT OR UPDATE OR DELETE"),
    ("ams_sap_student_profiles", "sap_profile_guard", "INSERT OR UPDATE OR DELETE"),
    ("ams_sap_student_progression", "sap_progression_guard", "INSERT OR UPDATE OR DELETE"),
    ("ams_sap_batch_corrections", "sap_correction_guard", "UPDATE OR DELETE"),
    ("ams_sap_admission_windows", "sap_window_guard", "UPDATE OR DELETE"),
    ("ams_sap_semester_admissions", "sap_admission_guard", "INSERT OR UPDATE OR DELETE"),
    ("ams_sap_clearance_form_templates", "sap_template_guard", "UPDATE OR DELETE"),
    ("ams_sap_clearance_cases", "sap_case_guard", "UPDATE OR DELETE"),
    ("ams_sap_fee_structures", "sap_fee_structure_guard", "UPDATE OR DELETE"),
    ("ams_sap_fee_structure_lines", "sap_fee_line_guard", "INSERT OR UPDATE OR DELETE"),
    ("ams_sap_fee_obligations", "sap_obligation_guard", "UPDATE OR DELETE"),
    ("ams_sap_payments", "sap_payment_guard", "INSERT OR UPDATE OR DELETE"),
    ("ams_sap_payment_events", "sap_event_guard", "UPDATE OR DELETE"),
)
_FUNC_NAMES = [
    "sap_append_only", "sap_event_guard", "sap_batch_guard", "sap_structure_guard", "sap_term_guard", "sap_profile_guard",
    "sap_progression_guard", "sap_correction_guard", "sap_window_guard", "sap_admission_guard", "sap_template_guard", "sap_case_guard",
    "sap_fee_structure_guard", "sap_fee_line_guard", "sap_obligation_guard", "sap_payment_guard", "sap_payment_confirmed_check",
    "sap_confirmation_check", "sap_purge_allowed",
]


def upgrade() -> None:
    conn = op.get_bind()
    for sql in _FUNCTIONS:
        conn.exec_driver_sql(sql)
    for t in _APPEND_ONLY:
        conn.exec_driver_sql(_trg(f"trg_{t}_append_only", t, "BEFORE UPDATE OR DELETE", "sap_append_only"))
        conn.exec_driver_sql(_trg(f"trg_{t}_no_truncate", t, "BEFORE TRUNCATE", "sap_append_only", "STATEMENT"))
    for t, fn, events in _GUARDED:
        conn.exec_driver_sql(_trg(f"trg_{t}_guard", t, f"BEFORE {events}", fn))
    conn.exec_driver_sql(
        "CREATE CONSTRAINT TRIGGER trg_ams_sap_payments_confirmed AFTER INSERT OR UPDATE OF status ON ams_sap_payments "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION sap_payment_confirmed_check()")
    conn.exec_driver_sql(
        "CREATE CONSTRAINT TRIGGER trg_ams_sap_confirmations_check AFTER INSERT ON ams_sap_payment_confirmations "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION sap_confirmation_check()")


def downgrade() -> None:
    conn = op.get_bind()
    for t in _APPEND_ONLY:
        conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS trg_{t}_append_only ON {t}")
        conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS trg_{t}_no_truncate ON {t}")
    for t, _fn, _ev in _GUARDED:
        conn.exec_driver_sql(f"DROP TRIGGER IF EXISTS trg_{t}_guard ON {t}")
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_payments_confirmed ON ams_sap_payments")
    conn.exec_driver_sql("DROP TRIGGER IF EXISTS trg_ams_sap_confirmations_check ON ams_sap_payment_confirmations")
    for f in _FUNC_NAMES:
        conn.exec_driver_sql(f"DROP FUNCTION IF EXISTS {f}()")
