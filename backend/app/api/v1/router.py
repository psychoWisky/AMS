from fastapi import APIRouter
from app.api.v1.endpoints import ug_moderation, ug_internship, ug_batch_review
from app.api.v1.endpoints import (
    auth, academic_calendar, courses, enrollment, grading,
    research, notifications, departments, admit_card, admission,
    credit_details, orientation, ppw, students, synopsis, external_examiner, thesis, thesis_evaluation, migration, progress_report,
    comprehensive_exam, faculty_deletion, faculty_membership, requests, results, revisions, sap_auth, sap_portal,
    sap_admin_foundations, sap_admin_admissions, sap_admin_payments, sap_admin_integration, sap_finance, sap_student, sap_payments_public, ug,
)
from app.core.sap.gateways import simulator_allowed

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(auth.router)
api_router.include_router(departments.router)
api_router.include_router(departments.admin_router)
api_router.include_router(academic_calendar.router)
api_router.include_router(courses.router)
api_router.include_router(enrollment.router)
api_router.include_router(grading.router)
api_router.include_router(research.router)
api_router.include_router(notifications.router)
api_router.include_router(admit_card.router)
api_router.include_router(admission.router)
api_router.include_router(credit_details.router)
api_router.include_router(orientation.router)
api_router.include_router(ppw.router)
api_router.include_router(students.router)
api_router.include_router(synopsis.router)
api_router.include_router(external_examiner.router)
api_router.include_router(thesis_evaluation.router)   # before thesis.router: /thesis/evaluation-form is not a thesis id
api_router.include_router(thesis.router)
api_router.include_router(migration.router)
api_router.include_router(progress_report.router)
api_router.include_router(comprehensive_exam.router)
api_router.include_router(faculty_deletion.router)
api_router.include_router(faculty_membership.router)
api_router.include_router(requests.router)
api_router.include_router(revisions.router)
api_router.include_router(results.router)
api_router.include_router(ug.router)
api_router.include_router(ug_moderation.router)
api_router.include_router(ug_batch_review.router)
api_router.include_router(ug_internship.router)
api_router.include_router(sap_auth.router)
api_router.include_router(sap_portal.router)
api_router.include_router(sap_admin_foundations.router)
api_router.include_router(sap_admin_admissions.router)
api_router.include_router(sap_admin_payments.router)
api_router.include_router(sap_admin_integration.router)
api_router.include_router(sap_student.router)
api_router.include_router(sap_finance.router)
api_router.include_router(sap_payments_public.router)
if simulator_allowed():
    # Development/test only: never mounted in production (see app.core.sap.gateways.simulator_allowed).
    from app.api.v1.endpoints import sap_dev_simulator
    api_router.include_router(sap_dev_simulator.router)
