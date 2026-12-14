"""AMS Authentication — login, refresh, me, user management."""
import hashlib, io, random, string, smtplib, uuid as uuid_lib
from email.mime.text import MIMEText
from datetime import datetime, date, timezone, timedelta
from typing import Optional, List, Literal
from uuid import UUID
from fastapi import APIRouter, Depends, HTTPException, status, Request, UploadFile, File
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_, select, func, update
from sqlalchemy.orm import selectinload
from pydantic import BaseModel, EmailStr, field_validator, model_validator
import openpyxl

from app.core.withdrawal import AMS_LOGIN_BLOCKED
from app.db.base import get_db
from app.core.demo_guard import is_blocked_demo_login
from app.core.security import verify_password, hash_password, create_access_token, create_refresh_token, decode_token, verify_token
from app.core.dependencies import (
    get_current_user, require_roles, require_incharge_academic_cell, is_profile_complete, get_missing_profile_fields,
    get_assigned_roles, get_assigned_role_assignments, pick_default_assignment, staff_user_clause,
)
from app.core.student_scope import INCHARGE_SCOPE_ROLES, incharge_scopes_held
from app.core import profile_fields as pf
from app.core.config import settings
from app.core.login_otp import start_challenge, consume_challenge
from app.core.email import enqueue_email
from app.core.bulk_upload import bulk_cell_to_str, parse_bulk_upload_file
from app.models.user import DEAN_ROLES, User, UserRole, RefreshToken, UserRoleAssignment, Designation, Department, DepartmentCollege, College
from sqlalchemy import inspect as sa_inspect
from app.models.audit import AuditLog
from app.core.roll_number import canonical_roll_error, find_numeric_equivalent, register_manual_roll
from app.core.role_exclusivity import SAP_EXCLUSIVE_ROLES, assert_role_compatible, is_exclusivity_violation, lock_and_get_held_roles
from app.core.super_admin_guard import count_other_active_super_admins, is_active_super_admin, lock_actor_and_target
from app.core.user_removal import assert_can_deactivate, hard_delete_user, removal_impact
# Programme<->Department many-to-many redesign — shared validation, whenever
# both fields are supplied together they must form a real association.
# Neither field becomes mandatory by importing this (Faculty/HOD keep working
# with Department-only or neither, exactly as today).
from app.api.v1.endpoints.departments import validate_program_department_pair, validate_department_college_pair

router = APIRouter(prefix="/auth", tags=["Auth"])

# BUSINESS_LOGIC.md Section N.2 — implementation assumption: staff/faculty AVFU
# email domain, matching the convention already used by every seeded staff
# account (seed.py). Not a secret; not sourced from .env.
_AVFU_STAFF_EMAIL_DOMAIN = "avfu.ac.in"
_FACULTY_TITLES = ("Dr.", "Mr", "Mrs", "Miss")

# Incharge Academic Cell / DPGS task (this revision) — Section 3.1/8's
# confirmed business rule: exactly one active holder of EACH of these two
# roles at a time (the same user MAY hold both simultaneously — that is a
# different constraint, not enforced here). See migration
# `0016_incharge_dpgs_roles` for the database-level partial unique index
# that is the actual source of truth; the check in add_user_role() below is
# a friendly pre-flight only.
#
# External Examiner Selection task — VICE_CHANCELLOR is single-holder too
# (migration `0026_vc_examiner_roles` widened the SAME partial unique index
# to also cover it; see that migration's and UserRole's docstrings). It
# belongs in this tuple for the same reason INCHARGE_ACADEMIC_CELL/DPGS do —
# omitting it here left the DB constraint as the only enforcement, so a
# conflicting assignment still failed (409), but with the generic
# "conflicts with a single-holder role" message instead of naming the
# current holder like the other two single-holder roles do.
_SINGLE_HOLDER_ROLES = (
    *INCHARGE_SCOPE_ROLES, UserRole.DPGS, UserRole.VICE_CHANCELLOR, UserRole.REGISTRAR,
    UserRole.CONTROLLER_OF_EXAMINATION, UserRole.SAP_FINANCE, *DEAN_ROLES, UserRole.VCC_DIRECTOR,
)
_ROLE_DISPLAY_NAMES = {
    UserRole.INCHARGE_ACADEMIC_CELL_PG_VETERINARY: "Incharge Academic Cell (PG – Veterinary)",
    UserRole.INCHARGE_ACADEMIC_CELL_UG_VETERINARY: "Incharge Academic Cell (UG – Veterinary)",
    UserRole.INCHARGE_ACADEMIC_CELL_PG_FISHERY: "Incharge Academic Cell (PG – Fishery)",
    UserRole.INCHARGE_ACADEMIC_CELL_UG_FISHERY: "Incharge Academic Cell (UG – Fishery)",
    UserRole.DPGS: "DPGS",
    UserRole.VICE_CHANCELLOR: "Vice Chancellor",
    UserRole.REGISTRAR: "Registrar",
    UserRole.CONTROLLER_OF_EXAMINATION: "Controller of Examination",
    UserRole.SAP_ADMIN: "SAP Administrator",
    UserRole.SAP_FINANCE: "Finance & Accounts",
    UserRole.DEAN_VETERINARY: "Dean Veterinary",
    UserRole.DEAN_FISHERY: "Dean Fishery",
    UserRole.ASSOCIATE_DEAN: "Associate Dean",
    UserRole.VCC_DIRECTOR: "Director, Veterinary Clinical Complex",
}


class LoginRequest(BaseModel):
    email: EmailStr
    password: str

class LoginOtpRequest(BaseModel):
    challenge_id: str
    otp: str

class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user: dict

class RefreshRequest(BaseModel):
    refresh_token: str

class CreateUserRequest(BaseModel):
    email: EmailStr
    password: str
    first_name: str
    middle_name: Optional[str] = None
    last_name: str
    role: UserRole
    designation: Optional[str] = None
    mobile: Optional[str] = None
    department_id: Optional[UUID] = None
    program_id: Optional[UUID] = None
    employee_id: Optional[str] = None
    student_roll: Optional[str] = None

    @field_validator("mobile")
    @classmethod
    def _mobile(cls, v):
        return pf.check_mobile(v)  # optional: blank -> None
    admission_year: Optional[int] = None
    # College/Outstation + Department-mapping task (this revision) — Super
    # Admin may assign a College/Outstation at creation time, same as Edit
    # User already supports (UpdateUserRequest.college_id below). Not
    # required: a user may legitimately have no College/Outstation (most
    # existing users today have none — see create_user's validation, which
    # only runs when a value is actually supplied). No default is ever
    # assigned when omitted.
    college_id: Optional[UUID] = None

# Widened (this task's confirmed requirement) to also cover the fields Super
# Admin actually enters on the Add User form — first/middle/last name and
# email — so Edit User can correct the same fields Create User captured.
# Password is deliberately NOT here: password changes go through the
# dedicated change-password/admin-reset endpoints, never this generic
# field-patch endpoint. `email` is handled specially in update_user() (must
# stay lowercase + unique), so it is excluded from the generic setattr loop
# there even though it's listed here.
class UpdateUserRequest(BaseModel):
    email: Optional[EmailStr] = None
    first_name: Optional[str] = None
    middle_name: Optional[str] = None
    last_name: Optional[str] = None
    role: Optional[UserRole] = None
    designation: Optional[str] = None
    mobile: Optional[str] = None
    department_id: Optional[UUID] = None
    program_id: Optional[UUID] = None
    employee_id: Optional[str] = None
    student_roll: Optional[str] = None
    admission_year: Optional[int] = None
    is_active: Optional[bool] = None
    # Super Admin edits the WHOLE user profile (the same fields a user sees on
    # "My Profile", plus title / employee id / college). Optional text fields
    # may be cleared by sending null or a blank string; see update_user.
    title: Optional[str] = None
    date_of_birth: Optional[date] = None
    gender: Optional[str] = None
    blood_group: Optional[str] = None
    father_name: Optional[str] = None
    # ABC ID is a student-only identifier (never applicable to staff) — this
    # admin endpoint only ever targets staff accounts (students are managed
    # under /students), so no abc_id field exists here at all.
    address: Optional[str] = None
    college_id: Optional[UUID] = None

    @field_validator("title")
    @classmethod
    def _title(cls, v):
        return pf.canonical_choice(v, pf.TITLES, "Title")

    @field_validator("gender")
    @classmethod
    def _gender(cls, v):
        return pf.canonical_choice(v, pf.GENDERS, "Gender")

    @field_validator("blood_group")
    @classmethod
    def _blood_group(cls, v):
        return pf.canonical_choice(v, pf.BLOOD_GROUPS, "Blood group")

    @field_validator("mobile")
    @classmethod
    def _mobile(cls, v):
        return pf.check_mobile(v)

    @field_validator("date_of_birth")
    @classmethod
    def _dob(cls, v):
        return pf.check_date_of_birth(v)

    @field_validator("designation", "employee_id", "father_name", "address", "middle_name")
    @classmethod
    def _blank_to_none(cls, v):
        return pf.blank_to_none(v)

# Self-service profile edit (BUSINESS_LOGIC.md K.1). Deliberately a SEPARATE,
# narrower schema from UpdateUserRequest — that endpoint is admin-only and
# accepts any field via exclude_none; this one is field-restricted by design
# so a student can never write Batch Year/Degree/Roll No./Email through it.
class UpdateMyProfileRequest(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    date_of_birth: Optional[date] = None
    gender: Optional[str] = None
    blood_group: Optional[str] = None
    mobile: Optional[str] = None
    father_name: Optional[str] = None
    abc_id: Optional[str] = None
    address: Optional[str] = None

# This task's confirmed requirement: the self-service change-password UI no
# longer collects the current password — `get_current_user` (JWT session)
# already authorizes the caller to change their own password, so a redundant
# current-password check is not required for authorization. `confirm_password`
# exists purely for API/UI-boundary validation (must match new_password) and
# is deliberately never persisted anywhere.
class ChangePasswordRequest(BaseModel):
    new_password: str
    confirm_password: str

    @model_validator(mode="after")
    def check_passwords_match(self):
        # BUSINESS_LOGIC.md AU.6: at least 8 characters with a letter and a digit (the UI shows these rules live).
        if len(self.new_password) < 8:
            raise ValueError("New password must be at least 8 characters.")
        if not any(c.isalpha() for c in self.new_password) or not any(c.isdigit() for c in self.new_password):
            raise ValueError("New password must contain at least one letter and one number.")
        if self.new_password != self.confirm_password:
            raise ValueError("New password and confirm password do not match.")
        return self


# Super Admin / Academic Admin administrative reset of another user's
# password (Issue 6). No old-password field — the admin does not know and is
# never shown the target's existing password. `confirm_password` is
# validated the same way as above and never stored.
class AdminResetPasswordRequest(BaseModel):
    new_password: str
    confirm_password: str

    @model_validator(mode="after")
    def check_passwords_match(self):
        if len(self.new_password) < 8:
            raise ValueError("New password must be at least 8 characters.")
        if self.new_password != self.confirm_password:
            raise ValueError("New password and confirm password do not match.")
        return self


# HOD "Add Faculty" (BUSINESS_LOGIC.md Section N.2/N.3). Deliberately a
# separate, narrower schema from CreateUserRequest: role is always FACULTY,
# department is never client-supplied (forced to the caller's own department
# in the endpoint, not merely defaulted here), designation/title are
# closed-choice, and no password field exists — the initial password is
# always the AVFU email itself (Section N.2's confirmed demo rule).
class CreateFacultyRequest(BaseModel):
    title: Literal["Dr.", "Mr", "Mrs", "Miss"]
    first_name: str
    middle_name: Optional[str] = None
    last_name: str
    date_of_birth: date
    gender: str
    email: EmailStr
    mobile: str
    # Validated against active app.models.user.Designation rows at request
    # time (create_faculty), not a static Literal — designation-management
    # task, replaces the previously hardcoded 3-value list.
    designation: str
    address: str

    @field_validator("email")
    @classmethod
    def _must_be_avfu_email(cls, v: str) -> str:
        if not v.lower().endswith("@" + _AVFU_STAFF_EMAIL_DOMAIN):
            raise ValueError(f"Email must be an AVFU account (@{_AVFU_STAFF_EMAIL_DOMAIN}).")
        return v.lower()


# HOD: Edit Faculty (own department only) — deliberately a SEPARATE, narrower
# schema from UpdateUserRequest (Super Admin's own edit), not an extension of
# that endpoint's authorization: role, department_id and is_active are never
# accepted here at all, so an HOD can never reassign a faculty's role or
# department, or deactivate them, through this path. No abc_id field either —
# that identifier is student-only and student-viewable-only (see
# UpdateUserRequest/update_my_profile's own comments on this).
class UpdateFacultyRequest(BaseModel):
    email: Optional[EmailStr] = None
    first_name: Optional[str] = None
    middle_name: Optional[str] = None
    last_name: Optional[str] = None
    designation: Optional[str] = None
    mobile: Optional[str] = None
    program_id: Optional[UUID] = None
    employee_id: Optional[str] = None
    title: Optional[str] = None
    date_of_birth: Optional[date] = None
    gender: Optional[str] = None
    blood_group: Optional[str] = None
    father_name: Optional[str] = None
    address: Optional[str] = None
    college_id: Optional[UUID] = None

    @field_validator("title")
    @classmethod
    def _title(cls, v):
        return pf.canonical_choice(v, pf.TITLES, "Title")

    @field_validator("gender")
    @classmethod
    def _gender(cls, v):
        return pf.canonical_choice(v, pf.GENDERS, "Gender")

    @field_validator("blood_group")
    @classmethod
    def _blood_group(cls, v):
        return pf.canonical_choice(v, pf.BLOOD_GROUPS, "Blood group")

    @field_validator("mobile")
    @classmethod
    def _mobile(cls, v):
        return pf.check_mobile(v)

    @field_validator("date_of_birth")
    @classmethod
    def _dob(cls, v):
        return pf.check_date_of_birth(v)

    @field_validator("designation", "employee_id", "father_name", "address", "middle_name")
    @classmethod
    def _blank_to_none(cls, v):
        return pf.blank_to_none(v)


def _student_program_level(u: User):
    program = u.__dict__.get("program")   # only when eager-loaded: a lazy load would fail under the async session
    return program.level if program is not None and u.role == UserRole.STUDENT else None


def _user_dict(u: User, *, include_abc_id: bool = False) -> dict:
    # ABC ID hardening (this revision) — `include_abc_id` is explicit and
    # defaults to False: ABC ID is a student-only, student-viewable-only
    # identifier (see UpdateMyProfileRequest/update_my_profile), so every
    # call site must opt IN by name rather than this helper assuming a
    # caller's target is always safe to expose. Pass True ONLY at a true
    # self-view call site (the subject `u` is the authenticated caller
    # themselves, from `get_current_user`/`_issue_tokens`/role-switching) —
    # never for a call site that serializes some OTHER user (staff
    # directory, HOD's faculty edit, Super Admin's user edit, etc.), even
    # though today's other call sites happen to only ever target non-student
    # users anyway. This is a defense-in-depth guard against a FUTURE call
    # site forgetting that constraint, not a reaction to a found leak.
    #
    # `include_abc_id=True` alone is still not sufficient to surface the
    # value below: it is additionally gated on the CURRENT SESSION's active
    # role being STUDENT (the same `active` assignment this function already
    # computes for the `active_role` field, never a stale/legacy `User.role`
    # value) — a multi-role account (e.g. Faculty AND Student) must not see
    # its own ABC ID while a session is actively acting as Faculty, mirroring
    # update_my_profile's identical write-side gate exactly.
    # Multi-role/multi-department task (this revision, extending the
    # earlier multi-role/role-switching task) — `role`/`department_id`
    # remain for legacy/display compatibility only (see their own model
    # docstrings). `assigned_role_assignments`/`active_role_assignment_id`/
    # `active_department_id` are the real authorization-relevant fields now:
    # the same role can repeat across departments, so a flat role-name list
    # is no longer sufficient — the frontend needs the full (role,
    # department) pairs to render/switch between e.g. "HOD — Agriculture"
    # and "HOD — Veterinary" as distinct, independently-selectable contexts.
    # Populated by get_current_user/_issue_tokens onto the transient
    # `assigned_role_assignments`/`active_role_assignment` attributes; falls
    # back to a single synthetic legacy-role entry only for a caller that
    # built a `User` without going through either of those paths.
    assignments = getattr(u, "assigned_role_assignments", None) or [
        UserRoleAssignment(user_id=u.id, role=u.role, department_id=u.department_id if u.role in (UserRole.HOD, UserRole.FACULTY) else None)
    ]
    active = getattr(u, "active_role_assignment", None) or assignments[0]
    return {
        "id": str(u.id),
        "email": u.email,
        "full_name": u.full_name,
        "title": u.title,
        "first_name": u.first_name,
        "middle_name": u.middle_name,
        "last_name": u.last_name,
        "mobile": u.mobile,
        "role": u.role.value,
        # Legacy, back-compat: distinct role NAMES only (no department
        # detail) — kept so any not-yet-updated frontend code reading this
        # array as `string[]` doesn't break. New code should read
        # `assigned_role_assignments` instead.
        "assigned_roles": sorted({a.role.value for a in assignments}),
        "active_role": active.role.value,
        "assigned_role_assignments": [_assignment_dict(a) for a in assignments],
        "active_role_assignment_id": str(active.id) if getattr(active, "id", None) else None,
        "active_department_id": str(active.department_id) if active.department_id else None,
        "designation": u.designation,
        "department_id": str(u.department_id) if u.department_id else None,
        # Your Profile Department/College display task (this revision) —
        # resolved NAME for the CURRENTLY ACTIVE department/session context,
        # not every department this user might hold a role in: for a
        # department-bearing active assignment (HOD/FACULTY), the name comes
        # from that assignment's own `department` (already eager-loaded by
        # get_assigned_role_assignments); for a STUDENT (whose assignment is
        # always departmentless) or any other departmentless active role,
        # falls back to the user's own `User.department` (their home
        # department — eager-loaded by get_current_user). A multi-department
        # FACULTY member therefore sees only their currently active
        # department here, never a concatenation of all of them — switching
        # roles/departments changes this value on the next request, with no
        # new API call required.
        "department_name": (
            active.department.name if getattr(active, "department", None)
            else (u.department.name if getattr(u, "department", None) else None)
        ),
        # Bulk Faculty/User Excel Upload task (this revision) — College is
        # part of the user's own profile now (User.college_id).
        "college_id": str(u.college_id) if u.college_id else None,
        "college_name": u.college.name if getattr(u, "college", None) else None,
        "program_id": str(u.program_id) if u.program_id else None,
        # The student's programme level ("UG" / "PG" / "PhD"): the frontend hides PG/PhD-only modules from UG students with it. Null for staff and when unknown.
        "program_level": _student_program_level(u),
        "student_roll": u.student_roll,
        "employee_id": u.employee_id,
        "admission_year": u.admission_year,
        "is_active": u.is_active,
        "date_of_birth": u.date_of_birth.isoformat() if u.date_of_birth else None,
        "gender": u.gender,
        "blood_group": u.blood_group,
        "father_name": u.father_name,
        "abc_id": u.abc_id if (include_abc_id and active.role == UserRole.STUDENT) else None,
        "address": u.address,
        "must_change_password": u.must_change_password,
        "profile_complete": is_profile_complete(u),
        "missing_profile_fields": get_missing_profile_fields(u),
    }


async def _issue_tokens(user: User, request: Request, db: AsyncSession) -> TokenResponse:
    """Multi-role/multi-department task (extending the earlier multi-role/
    role-switching task). The access token's old `role` claim was write-only
    dead data (confirmed by investigation: nothing ever read it back —
    `require_roles` always re-checked the live DB row). It is replaced by a
    `sid` claim pointing at the RefreshToken row created here, which is this
    app's natural per-login/per-device "session" unit; that row (not the
    token) is where the active ASSIGNMENT (role + department together)
    actually lives, re-read fresh on every request
    (app.core.dependencies.get_current_user) — the token still proves
    nothing about role by itself, exactly like `sub` already didn't prove
    account validity by itself."""
    assignments = await get_assigned_role_assignments(user.id, db)
    if not assignments:
        # Defensive self-heal for a pre-migration/legacy account (see
        # get_current_user's identical fallback) — persist it so it's no
        # longer missing on the next login.
        fallback = UserRoleAssignment(
            user_id=user.id, role=user.role,
            department_id=user.department_id if user.role in (UserRole.HOD, UserRole.FACULTY) else None,
        )
        db.add(fallback)
        await db.flush()
        assignments = [fallback]

    initial_active = pick_default_assignment(assignments, None, user.role)
    rt_id = uuid_lib.uuid4()
    access_token = create_access_token(str(user.id), {"sid": str(rt_id)})
    refresh_token = create_refresh_token(str(user.id))
    token_hash = hashlib.sha256(refresh_token.encode()).hexdigest()
    rt = RefreshToken(
        id=rt_id, user_id=user.id, token_hash=token_hash,
        device_info=request.headers.get("user-agent", ""), active_role_assignment_id=initial_active.id,
    )
    db.add(rt)
    user.active_role_assignment = initial_active
    user.active_role = initial_active.role
    user.active_department_id = initial_active.department_id
    user.assigned_roles = [a.role for a in assignments]
    user.assigned_role_assignments = assignments
    # Self-view: `user` is the account that just authenticated — including
    # their own ABC ID (if a student) is correct here.
    return TokenResponse(access_token=access_token, refresh_token=refresh_token, user=_user_dict(user, include_abc_id=True))


_SAP_ADMIN_AMS_LOGIN_DETAIL = "SAP Administrator accounts cannot sign in to AMS. Please use the SAP Administrator portal."


_SAP_FINANCE_AMS_LOGIN_DETAIL = "Finance & Accounts accounts cannot sign in to AMS. Please use the SAP Finance portal."


async def _holds_sap_admin(user: User, db: AsyncSession) -> bool:
    """True when the account holds a SAP-exclusive role (SAP Administrator or Finance & Accounts): legacy `User.role` OR any
    assignment row (exclusivity keeps these consistent, but the check reads both so it never depends on that)."""
    return await _sap_exclusive_role_of(user, db) is not None


async def _sap_exclusive_role_of(user: User, db: AsyncSession):
    if user.role in SAP_EXCLUSIVE_ROLES:
        return user.role
    # Filtered in PYTHON (not with an `IN (enum literals)` predicate) so an AMS sign-in never depends on a database enum label: during a rollout where
    # the code is ahead of migration 0061 the `SAP_FINANCE` label does not exist yet and a predicate naming it would fail EVERY AMS login.
    roles = (await db.execute(select(UserRoleAssignment.role).where(UserRoleAssignment.user_id == user.id))).scalars().all()
    return next((r for r in roles if r in SAP_EXCLUSIVE_ROLES), None)


def _sap_ams_login_detail(role) -> str:
    return _SAP_FINANCE_AMS_LOGIN_DETAIL if role == UserRole.SAP_FINANCE else _SAP_ADMIN_AMS_LOGIN_DETAIL


@router.post("/login")   # TokenResponse, or the OTP challenge when two-factor sign-in is on
async def login(payload: LoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(User).options(selectinload(User.department), selectinload(User.college), selectinload(User.program))
        .where(User.email == payload.email.lower())
    )
    user = result.scalar_one_or_none()
    if is_blocked_demo_login(payload.email) or not user or not user.hashed_password or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Incorrect email or password.")   # demo accounts never log in on production
    if not user.is_active:
        raise HTTPException(status_code=403, detail="Account deactivated.")
    if user.withdrawn_at:
        raise HTTPException(status_code=403, detail=AMS_LOGIN_BLOCKED)
    # SAP Phase 1 — a SAP Administrator signs in only through the SAP portal. Refused (after the credentials were verified,
    # so this reveals nothing to a stranger) BEFORE any session row is created.
    _excl = await _sap_exclusive_role_of(user, db)
    if _excl is not None:
        raise HTTPException(status_code=403, detail=_sap_ams_login_detail(_excl))
    if settings.LOGIN_OTP_REQUIRED:
        return await start_challenge(db, user, "ams")
    resp = await _issue_tokens(user, request, db)
    await db.commit()
    return resp


@router.post("/login/verify", response_model=TokenResponse)
async def login_verify(payload: LoginOtpRequest, request: Request, db: AsyncSession = Depends(get_db)):
    """Second login step: the emailed OTP (or the master OTP) for the challenge `/auth/login` returned. Every rule is re-checked."""
    row = await consume_challenge(db, payload.challenge_id, payload.otp, "ams", request)
    user = (await db.execute(
        select(User).options(selectinload(User.department), selectinload(User.college), selectinload(User.program)).where(User.id == row.user_id)
    )).scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=403, detail="Account deactivated.")
    if user.withdrawn_at:
        raise HTTPException(status_code=403, detail=AMS_LOGIN_BLOCKED)
    _excl = await _sap_exclusive_role_of(user, db)
    if _excl is not None:
        raise HTTPException(status_code=403, detail=_sap_ams_login_detail(_excl))
    resp = await _issue_tokens(user, request, db)
    await db.commit()
    return resp


@router.post("/refresh", response_model=TokenResponse)
async def refresh(payload: RefreshRequest, request: Request, db: AsyncSession = Depends(get_db)):
    user_id = verify_token(payload.refresh_token, "refresh")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid refresh token.")
    token_hash = hashlib.sha256(payload.refresh_token.encode()).hexdigest()
    result = await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash, RefreshToken.is_revoked == False))
    stored = result.scalar_one_or_none()
    if not stored:
        raise HTTPException(status_code=401, detail="Refresh token revoked.")
    # SAP Phase 1 — scope boundary: only an ordinary AMS session (scope NULL) can be refreshed here. A SAP-scoped
    # refresh token is rejected WITHOUT being consumed (it stays valid for `/sap/auth/refresh`).
    if stored.scope is not None:
        raise HTTPException(status_code=401, detail="Invalid refresh token.")
    stored.is_revoked = True
    result = await db.execute(
        select(User).options(selectinload(User.department), selectinload(User.college), selectinload(User.program))
        .where(User.id == user_id, User.is_active == True)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=401, detail="User not found.")
    if user.withdrawn_at:
        raise HTTPException(status_code=403, detail=AMS_LOGIN_BLOCKED)
    _excl = await _sap_exclusive_role_of(user, db)
    if _excl is not None:
        raise HTTPException(status_code=403, detail=_sap_ams_login_detail(_excl))
    resp = await _issue_tokens(user, request, db)
    await db.commit()
    return resp


@router.post("/logout")
async def logout(payload: RefreshRequest, db: AsyncSession = Depends(get_db), _: User = Depends(get_current_user)):
    token_hash = hashlib.sha256(payload.refresh_token.encode()).hexdigest()
    result = await db.execute(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    token = result.scalar_one_or_none()
    if token:
        token.is_revoked = True
    await db.commit()
    return {"message": "Signed out."}


@router.get("/me")
async def me(user: User = Depends(get_current_user)):
    # Self-view: including the caller's own ABC ID (if a student) is correct here.
    return _user_dict(user, include_abc_id=True)


@router.patch("/me")
async def update_my_profile(
    body: UpdateMyProfileRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Self-service profile edit — any authenticated user may edit their own
    permitted fields. Field set is restricted by UpdateMyProfileRequest itself
    (see its docstring) rather than by role, so this is safe for any role to call.
    ABC ID is the one exception: it is a student-only identifier, so a
    non-student caller may never set it on themselves even though the shared
    schema (students also use this endpoint) still carries the field."""
    if "abc_id" in body.model_fields_set and user.active_role != UserRole.STUDENT:
        raise HTTPException(status_code=403, detail="ABC ID is only applicable to student accounts.")
    for field, value in body.model_dump(exclude_none=True).items():
        setattr(user, field, value)
    await db.commit()
    # Self-view: including the caller's own ABC ID (if a student) is correct here.
    return _user_dict(user, include_abc_id=True)


@router.post("/change-password")
async def change_password(
    body: ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Authorization for this action comes from the caller's authenticated
    # session (get_current_user / JWT) — this task's confirmed product
    # decision is that the caller is not additionally required to re-prove
    # knowledge of their current password. Match/length validation already
    # happened in ChangePasswordRequest; confirm_password is never stored.
    if user.hashed_password and verify_password(body.new_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="The new password must be different from your current (temporary) password.")
    user.hashed_password = hash_password(body.new_password)
    user.must_change_password = False
    # AU.6: every OTHER session of the account is logged out; this one continues.
    active = getattr(user, "_active_session", None)
    await db.execute(update(RefreshToken).where(RefreshToken.user_id == user.id, RefreshToken.is_revoked == False,  # noqa: E712
                                                *([RefreshToken.id != active.id] if active else [])).values(is_revoked=True))
    await db.commit()
    return {"message": "Password changed."}


@router.post("/users/{user_id}/reset-password")
async def admin_reset_password(
    user_id: UUID,
    body: AdminResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    """Administrative password reset (Issue 6): Super Admin / Academic Admin
    sets a new password for another user without knowing or being shown the
    existing one. Reuses the same require_roles gate as create_user/update_user
    and the existing must_change_password convention (forces the target to
    pick their own password on next login), rather than introducing a new
    authorization mechanism."""
    target = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
    target.hashed_password = hash_password(body.new_password)
    target.must_change_password = True
    await db.commit()
    return {"message": "Password reset."}


# ── Admin: create users ───────────────────────────────────────────────────────

@router.post("/users", status_code=201)
async def create_user(
    body: CreateUserRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    existing = await db.execute(select(User).where(User.email == body.email.lower()))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Email already registered.")
    await validate_program_department_pair(body.program_id, body.department_id, db)
    # College/Outstation + Department-mapping task (this revision) — Super
    # Admin only (enforced by this endpoint's own `require_roles`, unchanged).
    # A client-supplied college_id is never trusted blindly: it must be a real,
    # existing College, and whenever a department is ALSO supplied, that exact
    # (department, college) pair must already be a confirmed association —
    # mirrors validate_program_department_pair's exact pattern/reasoning.
    if body.college_id is not None and not await db.get(College, body.college_id):
        raise HTTPException(status_code=400, detail="The specified college does not exist.")
    await validate_department_college_pair(body.department_id, body.college_id, db)

    # Incharge Academic Cell / DPGS task (Section 3.1/8) — this legacy
    # create-with-a-single-role path must honor the SAME "exactly one active
    # holder" invariant as the dedicated add_user_role endpoint; checked
    # BEFORE any row is created so a rejection never leaves a half-created
    # user behind. The database's own partial unique index (migration 0016)
    # remains the race-condition-safe backstop for both paths.
    if body.role in _SINGLE_HOLDER_ROLES:
        other = (await db.execute(
            select(UserRoleAssignment).where(UserRoleAssignment.role == body.role)
        )).scalar_one_or_none()
        if other:
            holder = await db.get(User, other.user_id)
            raise HTTPException(
                status_code=409,
                detail=f"{_ROLE_DISPLAY_NAMES.get(body.role, body.role.value)} is already assigned to "
                       f"{holder.full_name if holder else 'another user'}"
                       f"{f' ({holder.email})' if holder else ''}. Remove that assignment first.",
            )

    if body.student_roll:
        # A roll number supplied at creation follows the same rules as a manual correction:
        # canonical YEAR-CODE-NNN, globally unique (exact and numerically equivalent). The
        # database indexes remain the final guard against a concurrent request.
        fmt_error = canonical_roll_error(body.student_roll)
        if fmt_error:
            raise HTTPException(status_code=422, detail=fmt_error)
        if (await db.execute(select(User.id).where(User.student_roll == body.student_roll))).scalar_one_or_none() \
                or await find_numeric_equivalent(db, body.student_roll):
            raise HTTPException(status_code=409, detail="Roll number already in use.")

    user = User(
        email=body.email.lower(),
        hashed_password=hash_password(body.password),
        first_name=body.first_name,
        middle_name=body.middle_name,
        last_name=body.last_name,
        role=body.role,
        designation=body.designation,
        mobile=body.mobile,
        department_id=body.department_id,
        program_id=body.program_id,
        employee_id=body.employee_id,
        student_roll=body.student_roll,
        admission_year=body.admission_year,
        college_id=body.college_id,
        is_active=True,
        is_verified=True,
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError:
        # Lost a race on the email or roll-number unique index (the pre-checks above cannot see an
        # uncommitted concurrent request) — report it cleanly instead of a 500.
        await db.rollback()
        raise HTTPException(status_code=409, detail="Could not create user: the email or roll number is already in use.")
    # Multi-role/role-switching task — every user must have at least one
    # UserRoleAssignment row from the moment they exist (Section 6/41's
    # "every existing user has at least one assigned role" invariant applies
    # to every NEW user too, not only the migration backfill). Multi-
    # department task (this revision): the initial assignment's department
    # comes from this same request's `body.department_id` for HOD/FACULTY
    # (matching what was just set on the User row itself), NULL for every
    # other role.
    db.add(UserRoleAssignment(
        user_id=user.id, role=user.role,
        department_id=body.department_id if user.role in (UserRole.HOD, UserRole.FACULTY) else None,
        college_id=await _dean_college(user.role, body.college_id, db),
        assigned_by=admin.id,
    ))
    if body.student_roll:
        # Manual roll assignment at user creation: audit it and keep the
        # generator's counter (if one exists for its year/code) above it.
        db.add(AuditLog(
            user_id=admin.id, action="student_roll_manual_change", entity_type="student", entity_id=str(user.id),
            old_value={"student_roll": None}, new_value={"student_roll": body.student_roll},
            metadata_={"source": "POST /auth/users"},
        ))
    try:
        if body.student_roll:
            await register_manual_roll(db, body.student_roll)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail=f"{_ROLE_DISPLAY_NAMES.get(body.role, body.role.value)} was just assigned to another user. Please try again."
            if body.role in _SINGLE_HOLDER_ROLES else "Could not create user (a conflicting record already exists).",
        )
    return {"message": "User created.", "id": str(user.id)}


# Fields update_user never sets to null (unchanged legacy behavior: role/status/
# home department/programme/names are only ever replaced, not cleared).
_NOT_CLEARABLE_USER_FIELDS = {"email", "role", "is_active", "department_id", "program_id", "first_name", "last_name"}


@router.patch("/users/{user_id}")
async def update_user(
    user_id: UUID,
    body: UpdateUserRequest,
    db: AsyncSession = Depends(get_db),
    # External Examiner Selection task — DPGS is added here ONLY to reach the narrow,
    # role-filtered examiner-deactivation path immediately below. It gains no other
    # capability of this endpoint: every field/branch past that check still requires
    # Super Admin, enforced explicitly, not by widening this dependency's meaning.
    admin: User = Depends(require_roles(UserRole.SUPER_ADMIN, UserRole.DPGS)),
):
    target = await db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    if admin.active_role == UserRole.DPGS:
        # Narrow, role-filtered permission (Section 34): DPGS may ONLY deactivate an
        # EXTERNAL_EXAMINER account through this endpoint — nothing else about this
        # user, and no other target role. Checked before any other logic in this
        # function runs, so a DPGS caller can never reach the generic profile/role/
        # department-editing paths below, whatever the request body contains.
        if target.role != UserRole.EXTERNAL_EXAMINER:
            raise HTTPException(status_code=403, detail="DPGS may only manage External Examiner accounts.")
        touched = set(body.model_dump(exclude_unset=True).keys())
        if touched != {"is_active"} or body.is_active is not False:
            raise HTTPException(status_code=403, detail="DPGS may only deactivate an External Examiner account (is_active: false).")

    if target.role == UserRole.EXTERNAL_EXAMINER and body.is_active is False:
        # Assignment-aware deactivation (Section 8/12/23/24 of the confirmed rules) —
        # applies to EVERY caller (Super Admin included), not just DPGS: an examiner
        # with any assignment still `active` (this module never transitions one to
        # `completed` — that belongs to the future Thesis module) cannot be
        # deactivated, so their account remains usable for whichever student(s) they
        # are still assigned to.
        from app.models.external_examiner import ExternalExaminer, ExternalExaminerAssignment
        active_assignment = await db.execute(
            select(ExternalExaminerAssignment.id)
            .join(ExternalExaminer, ExternalExaminer.id == ExternalExaminerAssignment.examiner_id)
            .where(ExternalExaminer.user_id == target.id, ExternalExaminerAssignment.status == "active")
            .limit(1)
        )
        if active_assignment.scalar_one_or_none():
            raise HTTPException(status_code=409, detail="Cannot deactivate: this examiner has an active assignment. It must be completed or reassigned first.")

    # Student accounts are managed through the Students endpoints, never through
    # the generic user-management endpoint.
    is_staff = (await db.execute(select(User.id).where(User.id == user_id, staff_user_clause()))).scalar_one_or_none()
    if is_staff is None:
        raise HTTPException(status_code=400, detail="Student accounts are managed under Students.")

    # Locking protocol (app/core/super_admin_guard.py) — deactivating a user or changing their legacy role can take
    # Super Admin authority away, so a Super Admin caller doing either locks the ACTOR and the TARGET in ascending
    # user-id order (FOR NO KEY UPDATE), re-verifies the actor is still an active Super Admin, and re-reads the target
    # BEFORE the last-Super-Admin guard below reads any state. (DPGS is confined to the narrow examiner branch above.)
    # Not covered: an actor who is also the target (self-deactivation) locks a single row — see the module docstring.
    if admin.active_role == UserRole.SUPER_ADMIN and (body.is_active is False or body.role is not None):
        await lock_actor_and_target(db, admin.id, target.id)
        await db.refresh(target)
    if body.is_active is False and target.is_active:
        await assert_can_deactivate(db, target.id)   # BUSINESS_LOGIC.md AO — current work must be reassigned first

    # SAP Phase 1 — SAP_ADMIN is exclusive, in both directions, across the legacy `User.role` AND every
    # assignment. This legacy single-role field both sets `User.role` directly (the field loop below) and
    # adds an assignment, so the check must run BEFORE anything is applied. (Converting an SAP Administrator
    # to another role, or the reverse, is the dedicated replace-role operation.)
    if body.role is not None:
        await assert_role_compatible(db, target.id, body.role)

    demoting = body.role is not None and body.role != UserRole.SUPER_ADMIN
    deactivating = body.is_active is False
    # Last-Super-Admin check, evaluated under the shared advisory lock + row locks taken above (so it sees every committed
    # Super Admin-reducing change) and using the ONE definition of an active Super Admin (app/core/super_admin_guard.py: the
    # account can actually act as one — NOT the legacy `User.role` alone): if the target is an active Super Admin and the
    # request deactivates it or changes its role away from SUPER_ADMIN, at least one OTHER active Super Admin must exist. The
    # count excludes the target, so a self-targeted deactivation/demotion is refused when nobody else remains.
    if (demoting or deactivating) and await is_active_super_admin(db, target.id):
        if await count_other_active_super_admins(db, target.id) < 1:
            raise HTTPException(status_code=400, detail="Cannot change role/status: at least one active Super Admin must remain.")

    # BUSINESS_LOGIC.md Section N (role transition): promoting a user to HOD
    # must never create a departmentless HOD — the target's EXISTING
    # department_id (not a client-supplied one) becomes their HOD scope, so if
    # they have none, the transition is rejected rather than silently
    # assigning a default/random department.
    new_role = body.role if body.role is not None else target.role
    effective_department_id = body.department_id if body.department_id is not None else target.department_id
    if new_role == UserRole.HOD and not effective_department_id:
        raise HTTPException(
            status_code=400,
            detail="Cannot set role to HOD: this user has no department assigned. Assign a department first.",
        )

    # Programme<->Department many-to-many redesign — validate the EFFECTIVE
    # pair (after this patch is applied), not just whatever the request body
    # happens to include. Editing only Programme, or only Department, must
    # still be checked against whichever value the OTHER field already has —
    # e.g. changing Programme away from one that matches the student's
    # existing Department must be rejected, not silently saved.
    #
    # Only run this check when the request actually touches one of the two
    # fields — otherwise an update that doesn't mention program_id/
    # department_id at all (e.g. {"mobile": "..."}) would re-validate
    # whatever pair the target ALREADY has, and reject the request even for
    # unrelated fields on a user whose pre-existing pair is already
    # inconsistent (pre-commit review finding A1).
    if body.program_id is not None or body.department_id is not None:
        effective_program_id = body.program_id if body.program_id is not None else target.program_id
        await validate_program_department_pair(effective_program_id, effective_department_id, db)

    # email is handled explicitly (must stay lowercase + unique against other
    # users) rather than through the generic setattr loop below, since the DB
    # enforces a UNIQUE constraint on email and EmailStr does not lowercase.
    if body.email is not None:
        new_email = body.email.lower()
        if new_email != target.email:
            dupe = await db.execute(select(User).where(User.email == new_email, User.id != target.id))
            if dupe.scalar_one_or_none():
                raise HTTPException(status_code=409, detail="Email already registered.")
            target.email = new_email

    if body.college_id is not None and not await db.get(College, body.college_id):
        raise HTTPException(status_code=400, detail="The specified college does not exist.")

    # College/Outstation + Department-mapping task (this revision) — same
    # effective-pair reasoning as the Programme<->Department check above: only
    # re-validate when the request actually touches department_id or
    # college_id, against whichever value the OTHER field already has.
    if body.department_id is not None or body.college_id is not None:
        effective_college_id = body.college_id if body.college_id is not None else target.college_id
        await validate_department_college_pair(effective_department_id, effective_college_id, db)

    # Only fields actually sent are applied. A null/blank optional profile field
    # CLEARS it; fields that must always have a value (or whose clearing is
    # deliberately unsupported here) are ignored when null, as before.
    updates = body.model_dump(exclude_unset=True)
    updates.pop("email", None)
    for field, value in updates.items():
        if value is None and field in _NOT_CLEARABLE_USER_FIELDS:
            continue
        setattr(target, field, value)

    # Multi-role/role-switching task — this legacy single-role field remains
    # supported (Section 32: existing single-role admin flows keep working
    # unchanged), but setting it must never leave `User.role` pointing at a
    # role the user isn't actually assigned (Section 7's "must not remain an
    # independent authorization authority that can contradict assigned
    # roles"). This is purely ADDITIVE — it never removes another role a
    # Super Admin already granted via the new role-assignment endpoints.
    if body.role is not None:
        # Multi-department task (this revision) — the assignment this legacy
        # field can grant now needs a department dimension too, for the
        # SAME reason effective_department_id was computed above: department-
        # scoped roles are keyed on (role, department), not role alone.
        assignment_department_id = effective_department_id if body.role in (UserRole.HOD, UserRole.FACULTY) else None
        existing = await db.execute(
            select(UserRoleAssignment).where(
                UserRoleAssignment.user_id == target.id, UserRoleAssignment.role == body.role,
                UserRoleAssignment.department_id == assignment_department_id,
            )
        )
        if not existing.scalar_one_or_none():
            # Incharge Academic Cell / DPGS task (Section 3.1/8) — same
            # "exactly one active holder" invariant as add_user_role, applied
            # here too since this legacy single-role field can also grant a
            # NEW assignment (see the comment above).
            if body.role in _SINGLE_HOLDER_ROLES:
                other = (await db.execute(
                    select(UserRoleAssignment).where(UserRoleAssignment.role == body.role)
                )).scalar_one_or_none()
                if other and other.user_id != target.id:
                    holder = await db.get(User, other.user_id)
                    raise HTTPException(
                        status_code=409,
                        detail=f"{_ROLE_DISPLAY_NAMES.get(body.role, body.role.value)} is already assigned to "
                               f"{holder.full_name if holder else 'another user'}"
                               f"{f' ({holder.email})' if holder else ''}. Remove that assignment first.",
                    )
            db.add(UserRoleAssignment(user_id=target.id, role=body.role, department_id=assignment_department_id,
                                      college_id=await _dean_college(body.role, body.college_id if body.college_id is not None else target.college_id, db), assigned_by=admin.id))

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if is_exclusivity_violation(exc):
            raise HTTPException(
                status_code=409,
                detail="Another role change for this user conflicted with SAP Administrator exclusivity; nothing was changed. Please try again.",
            )
        raise HTTPException(
            status_code=409,
            detail=f"{_ROLE_DISPLAY_NAMES.get(body.role, body.role.value)} was just assigned to another user. Please try again."
            if body.role in _SINGLE_HOLDER_ROLES else "Could not update user (a conflicting record already exists).",
        )
    return {"message": "User updated."}


def _role_holder_condition(role: Optional[UserRole], department_id: Optional[UUID]):
    """SQL condition over `User` for "holds `role` (in `department_id`)", judged
    by `UserRoleAssignment` rows — NEVER by the legacy `User.role`/
    `User.department_id` columns, which are only a display "primary role" and
    "home department" and cannot describe a user who is e.g. FACULTY in two
    departments or HOD in one and FACULTY in another. A HOD/FACULTY
    assignment's own `department_id` is what places a user in a department;
    holding HOD never implies FACULTY. Uses `IN (subquery)` rather than a join,
    so a user with several matching assignments still appears exactly once.

    Students are not part of this directory at all (see `staff_user_clause`):
    they are managed under /students, where their department is
    `User.department_id`, as everywhere else in AMS."""
    ra = UserRoleAssignment
    if role is None and department_id is None:
        return None
    if role is None:
        return User.id.in_(select(ra.user_id).where(ra.department_id == department_id))
    conditions = [ra.role == role]
    if department_id:
        conditions.append(ra.department_id == department_id)
    return User.id.in_(select(ra.user_id).where(*conditions))


@router.get("/users/{user_id}/removal-impact")
async def get_removal_impact(
    user_id: UUID, db: AsyncSession = Depends(get_db), admin: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    """Dependency alerts shown before Deactivate / Delete (BUSINESS_LOGIC.md AO)."""
    target = await db.get(User, user_id)
    if not target:
        raise HTTPException(404, "User not found.")
    return await removal_impact(db, target, admin)


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: UUID, request: Request, db: AsyncSession = Depends(get_db), admin: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    """Hard delete — only for an account with no blocking work and no records; otherwise 409 (deactivate instead)."""
    snapshot = await hard_delete_user(db, user_id, admin, request)
    await db.commit()
    return {"message": f"{snapshot['name']} was deleted."}


@router.get("/users")
async def list_users(
    role: Optional[str] = None,
    department_id: Optional[UUID] = None,
    college_id: Optional[UUID] = None,
    include_inactive: bool = False,   # Super Admin only (Show inactive toggle) — ignored for every other role
    db: AsyncSession = Depends(get_db),
    # DPGS/VC remain global, read-only here (Section 10/32), unchanged. The
    # 4 scoped Incharge Academic Cell roles are additionally narrowed below
    # (Incharge Academic Cell scope-split task, this revision) — they gain
    # NO user-management capability from this alone either way
    # (create/update/role-assignment endpoints remain SUPER_ADMIN-only).
    user: User = Depends(require_roles(UserRole.SUPER_ADMIN, UserRole.HOD, *INCHARGE_SCOPE_ROLES, UserRole.DPGS, UserRole.VICE_CHANCELLOR, *DEAN_ROLES)),
    # External Examiner Selection task — VC gains this SAME read-only, unrestricted-scope access
    # (its own VC dashboard's faculty listing), never any user-management capability.
):
    """User directory. `role`/`department_id` filter by ROLE ASSIGNMENT (see
    `_role_holder_condition`): `?role=faculty` with a department means "has a
    FACULTY assignment in that department". Every returned user carries their
    real, paired `assigned_role_assignments` (id, role, department) — one
    entry per persisted `UserRoleAssignment`, never a synthesized one. The
    legacy `role`/`department_id`/`department_name` fields are the user's
    primary/home values, kept for display only. `active_*` fields are null
    here: a directory listing has no session, so no assignment is "active"."""
    role_enum: Optional[UserRole] = None
    if role:
        try:
            role_enum = UserRole(role.strip().lower())
        except ValueError:
            raise HTTPException(400, "Unknown role.")
        if role_enum == UserRole.STUDENT:
            raise HTTPException(400, "Students are not part of the user directory; they are managed under Students.")

    # BUSINESS_LOGIC.md Section N.4 — HOD is always scoped to the department of
    # their ACTIVE assignment, regardless of any client-supplied department_id.
    # Other roles keep their unrestricted behavior (optional department filter).
    scope_department_id = department_id
    dean_college = None
    if user.active_role in DEAN_ROLES:      # a Dean sees the faculty of their own college only (read-only)
        dean_college = getattr(user.active_role_assignment, "college_id", None)
        if not dean_college:
            return []
        role_enum = UserRole.FACULTY
    is_hod = user.active_role == UserRole.HOD
    if is_hod:
        if not user.active_department_id:
            return []
        scope_department_id = user.active_department_id

    # Assignments (and their departments) are loaded in one batched query each
    # — no per-user queries.
    # Students are excluded in SQL (not filtered in the browser): this is the
    # staff/system-user directory. Student accounts live under /students.
    q = (
        select(User).where(staff_user_clause())
        .options(
            selectinload(User.department).selectinload(Department.college_links).selectinload(DepartmentCollege.college),
            selectinload(User.college),
            selectinload(User.role_assignments).selectinload(UserRoleAssignment.department)
            .selectinload(Department.college_links).selectinload(DepartmentCollege.college),
        )
    )
    if not (include_inactive and user.active_role == UserRole.SUPER_ADMIN):
        q = q.where(User.is_active == True)  # noqa: E712
    if college_id:
        q = q.where(User.college_id == college_id)
    if dean_college:
        q = q.where(or_(User.college_id == dean_college, User.department_id.in_(select(DepartmentCollege.department_id).where(DepartmentCollege.college_id == dean_college))))
    condition = _role_holder_condition(role_enum, scope_department_id)
    if condition is not None:
        q = q.where(condition)
    result = await db.execute(q.order_by(User.first_name))
    rows = result.scalars().all()
    # Incharge Academic Cell scope-split task (this revision) — the staff
    # directory has no Programme concept to scope by (staff aren't students),
    # so this narrows by FACULTY (Veterinary/Fishery) only, via each staff
    # member's own `department.stream` — empirically reliable for real
    # academic departments (confirmed zero cross-contamination against the
    # production data), unlike `Program.faculty`'s reasoning elsewhere. A
    # staff member with no department at all (a global role, or the dual-
    # stream administrative department) is never shown to a scoped Incharge
    # viewer — deliberately conservative, since neither case can be matched
    # to a single faculty. This is a judgment call, not an AVFU-specified
    # rule — flagged in this revision's final report for confirmation.
    if user.active_role in INCHARGE_SCOPE_ROLES:
        held_faculties = {faculty for _, faculty in incharge_scopes_held(user)}
        rows = [u for u in rows if u.department and u.department.stream in held_faculties]
    users_out = []
    for u in rows:
        assignments = sorted(u.role_assignments, key=lambda a: (a.role.value, a.department.name if a.department else ""))
        if is_hod:
            # A HOD sees a colleague's assignments in their own department (and
            # department-less ones such as Student), not what they hold elsewhere.
            assignments = [a for a in assignments if a.department_id is None or a.department_id == scope_department_id]
        u.assigned_role_assignments = assignments
        # Other-user view (staff directory) — ABC ID is never included here,
        # regardless of caller (Super Admin/HOD/Incharge/DPGS/VC).
        d = _user_dict(u, include_abc_id=False)
        d["assigned_role_assignments"] = [_assignment_dict(a) for a in assignments]
        d["assigned_roles"] = sorted({a.role.value for a in assignments})
        d["active_role"] = None
        d["active_role_assignment_id"] = None
        d["active_department_id"] = None
        d["department_name"] = u.department.name if u.department else None
        # Home College/Outstation: the home department's mapping (BUSINESS_LOGIC.md AP), else the profile College.
        d["home_college_name"] = department_college_name(u.department) or (u.college.name if u.college else None)
        users_out.append(d)
    return users_out


# ── Multi-role / multi-department role assignment & switching (this revision) ──
#
# Assigned assignments (UserRoleAssignment — role AND department together,
# DB-authoritative, Super Admin managed) vs. active assignment
# (RefreshToken.active_role_assignment_id, session-scoped — see
# app.core.dependencies.get_current_user). `require_roles(...)` and every
# inline role branch across the backend read `user.active_role`/
# `user.active_department_id` (never `user.role`/`user.department_id`, never
# anything client-supplied), so a switch here takes effect on the very next
# request with no new token needed.
#
# Department rules per role, enforced below (Section 2.2-2.5):
#   HOD / FACULTY              — department_id REQUIRED, must be a real Department.
#   DPGS / the 4 INCHARGE_ACADEMIC_CELL_* scopes / SUPER_ADMIN / STUDENT — department_id must be NULL.
_DEPARTMENT_REQUIRED_ROLES = (UserRole.HOD, UserRole.FACULTY)


class SwitchRoleRequest(BaseModel):
    # Identifies the EXACT persisted assignment to switch into — never an
    # independent (role, department_id) pair a client could otherwise
    # mismatch into a combination the user was never actually granted
    # (Primary Objective's explicit "prefer assignment_id" instruction).
    assignment_id: UUID


class RoleAssignmentRequest(BaseModel):
    role: UserRole
    department_id: Optional[UUID] = None
    college_id: Optional[UUID] = None       # required for the three Dean roles, forbidden for every other role


async def _dean_college(role: UserRole, college_id, db: AsyncSession) -> Optional[UUID]:
    """The college of an assignment: required (and must exist) for a Dean role, never given to any other role."""
    if role in DEAN_ROLES:
        if college_id is None:
            raise HTTPException(status_code=400, detail=f"{_ROLE_DISPLAY_NAMES[role]} requires a college.")
        if not await db.get(College, college_id):
            raise HTTPException(status_code=400, detail="The specified college does not exist.")
        taken = (await db.execute(select(UserRoleAssignment).where(UserRoleAssignment.college_id == college_id))).scalars().first()
        if taken:
            raise HTTPException(status_code=409, detail="That college already has a Dean. Remove that assignment first.")
        return college_id
    if college_id is not None:
        raise HTTPException(status_code=400, detail=f"{_ROLE_DISPLAY_NAMES.get(role, role.value)} cannot be given a college.")
    return None


class ReplaceRoleRequest(BaseModel):
    """SAP Phase 1 — converts an account into, or out of, the exclusive SAP_ADMIN role in ONE transaction.
    Exactly one of `from_role` / `to_role` must be `sap_admin`. `department_id` applies to the DESTINATION
    role only (required for hod/faculty, forbidden for every other role — the same rule as add_user_role)."""
    from_role: UserRole
    to_role: UserRole
    department_id: Optional[UUID] = None
    reason: Optional[str] = None

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, v):
        if v is None:
            return None
        v = v.strip()
        if len(v) > 500:
            raise ValueError("Reason must be at most 500 characters.")
        return v or None


def department_college_name(dept: Optional[Department]) -> Optional[str]:
    """College/Outstation(s) a department is mapped to, ONLY if already eager-loaded (never a lazy load in async)."""
    if dept is None or "college_links" in sa_inspect(dept).unloaded:
        return None
    return ", ".join(sorted({link.college.name for link in dept.college_links if link.college})) or None


def _assignment_dict(a: UserRoleAssignment) -> dict:
    dept = getattr(a, "department", None)
    return {
        "id": str(a.id), "role": a.role.value,
        "department_id": str(a.department_id) if a.department_id else None,
        "department_name": dept.name if dept else None,
        # a Dean role carries its own college; every other role shows its department's college
        "college_id": str(a.college_id) if getattr(a, "college_id", None) else None,
        "college_name": a.college.name if getattr(a, "college", None) else department_college_name(dept),
    }


@router.post("/switch-role")
async def switch_role(
    body: SwitchRoleRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Backend-authoritative role switch. Verifies the requested assignment
    actually belongs to THIS user (re-read fresh by get_current_user above,
    never trusted from the request) before touching anything — an
    assignment id the user doesn't hold (including one belonging to a
    DIFFERENT user, or one that was just removed) is always rejected with
    403, regardless of what the client sends. Selecting a specific
    assignment id — not an independent role+department pair — is what makes
    it structurally impossible for the client to manufacture a combination
    (e.g. "HOD" + a department the user only holds "FACULTY" in) that was
    never actually granted."""
    assignments: list[UserRoleAssignment] = getattr(user, "assigned_role_assignments", [])
    target_assignment = next((a for a in assignments if a.id == body.assignment_id), None)
    if target_assignment is None:
        raise HTTPException(status_code=403, detail="This role/department assignment does not belong to your account.")

    session = getattr(user, "_active_session", None)
    if session is None:
        # Access token predates this feature (no `sid` claim) or its session
        # was revoked — role switching needs a live, identifiable session to
        # scope the change to. Short-lived access tokens make this a
        # narrow, self-resolving window; logging in again issues one.
        raise HTTPException(status_code=401, detail="Your session does not support role switching. Please log in again.")

    session.active_role_assignment_id = target_assignment.id
    user.active_role_assignment = target_assignment
    user.active_role = target_assignment.role
    user.active_department_id = target_assignment.department_id
    await db.commit()
    # Self-view: including the caller's own ABC ID (if a student) is correct here.
    return _user_dict(user, include_abc_id=True)


@router.get("/users/{user_id}/roles")
async def get_user_roles(
    user_id: UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    target = await db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
    assignments = await get_assigned_role_assignments(user_id, db)
    return {
        "user_id": str(user_id),
        # Legacy, back-compat shape (distinct role names only).
        "assigned_roles": sorted({a.role.value for a in assignments}),
        # Full (role, department) detail — what the new Super Admin UI needs.
        "assignments": [_assignment_dict(a) for a in assignments],
    }


@router.post("/users/{user_id}/roles", status_code=201)
async def add_user_role(
    user_id: UUID,
    body: RoleAssignmentRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    """Role assignment is Super Admin-only (Section 12) — the same
    authorization already used for create_user/update_user above, never
    self-service and never reachable by a user for their own account through
    any other endpoint."""
    target = await db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    # Department rule per role (Section 2.2-2.5) — HOD/FACULTY REQUIRE a
    # real department; every other role must NOT be given one (never
    # silently ignored — an explicit 400 if a client sends one anyway).
    if body.role in _DEPARTMENT_REQUIRED_ROLES:
        if not body.department_id:
            raise HTTPException(status_code=400, detail=f"{body.role.value.title()} requires a department.")
        dept = await db.get(Department, body.department_id)
        if not dept:
            raise HTTPException(status_code=400, detail="The specified department does not exist.")
    elif body.department_id is not None:
        raise HTTPException(
            status_code=400,
            detail=f"{_ROLE_DISPLAY_NAMES.get(body.role, body.role.value)} is institution-wide and cannot be given a department.",
        )

    # Multi-role/multi-department task (Section 2.4) — Super Admin is
    # exclusive in both directions: it cannot be layered onto a user who
    # already holds other roles, and no other role can be layered onto an
    # existing Super Admin. Resolving this requires removing the conflicting
    # assignment(s) first via this same endpoint's DELETE counterpart —
    # exactly the existing application workflow, not a new one.
    # SAP Phase 1 — SAP_ADMIN is exclusive in both directions (legacy `User.role` AND every assignment);
    # also locks the target user row so concurrent grants to the same user serialize. The database
    # triggers remain the final safeguard.
    held_roles = await assert_role_compatible(db, user_id, body.role)   # legacy `User.role` + every assignment

    existing_assignments = await get_assigned_role_assignments(user_id, db)
    existing_roles = {a.role for a in existing_assignments}
    if body.role == UserRole.SUPER_ADMIN and (existing_roles - {UserRole.SUPER_ADMIN}):
        raise HTTPException(
            status_code=409,
            detail="Cannot assign Super Admin: this user already holds other roles. Remove them first.",
        )
    # An account holds Super Admin authority through its assignment rows OR — when it has none at all (e.g. a seeded
    # account that never logged in) — through its legacy `User.role`; `held_roles` is the complete set, so a legacy-only
    # Super Admin is protected too (otherwise adding a role would silently strip its authority, bypassing the
    # last-Super-Admin protocol). Nothing here ever changes the target's legacy role.
    if UserRole.SUPER_ADMIN in (existing_roles | held_roles) and body.role != UserRole.SUPER_ADMIN:
        raise HTTPException(
            status_code=409,
            detail="Cannot assign an additional role to a Super Admin. Super Admin is exclusive — remove it first if this account should hold a different role.",
        )

    if any(a.role == body.role and a.department_id == body.department_id for a in existing_assignments):
        raise HTTPException(status_code=409, detail="This exact role/department assignment already exists for the user.")

    # Incharge Academic Cell / DPGS task — exactly one active holder each,
    # enforced here as a friendly, pre-flight check AND at the database
    # level (partial unique index, migration 0016) as the race-condition-
    # safe backstop caught below. The SAME user may hold both roles (this
    # check only looks for a DIFFERENT existing holder of the SAME role) —
    # a completely separate, still-permitted case, already handled by the
    # exact-duplicate check just above.
    if body.role in _SINGLE_HOLDER_ROLES:
        other = (await db.execute(
            select(UserRoleAssignment).where(UserRoleAssignment.role == body.role)
        )).scalar_one_or_none()
        if other:
            holder = await db.get(User, other.user_id)
            raise HTTPException(
                status_code=409,
                detail=f"{_ROLE_DISPLAY_NAMES.get(body.role, body.role.value)} is already assigned to "
                       f"{holder.full_name if holder else 'another user'}"
                       f"{f' ({holder.email})' if holder else ''}. Remove that assignment first before assigning it to someone else.",
            )

    db.add(UserRoleAssignment(user_id=user_id, role=body.role, department_id=body.department_id, college_id=await _dean_college(body.role, body.college_id, db), assigned_by=admin.id))
    try:
        await db.commit()
    except IntegrityError as exc:
        # Race-condition backstop (Section 8's explicit requirement) — two
        # concurrent assignment requests can both pass the pre-flight checks
        # above; the database's own unique constraints/partial indexes are
        # the actual source of truth and reject the loser.
        await db.rollback()
        if is_exclusivity_violation(exc):
            raise HTTPException(
                status_code=409,
                detail="This assignment conflicts with SAP Administrator exclusivity (another role change for this user was just made); nothing was changed.",
            )
        raise HTTPException(
            status_code=409,
            detail="This assignment was just created by another request, or conflicts with a single-holder role. Please refresh and try again.",
        )
    assignments = await get_assigned_role_assignments(user_id, db)
    return {
        "message": "Role assigned.",
        "assigned_roles": sorted({a.role.value for a in assignments}),
        "assignments": [_assignment_dict(a) for a in assignments],
    }


@router.delete("/users/{user_id}/roles/{role}")
async def remove_user_role(
    user_id: UUID,
    role: UserRole,
    department_id: Optional[UUID] = None,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    """Role removal takes effect immediately: any session currently active
    in the removed assignment self-heals to a deterministic fallback on its
    very next request (app.core.dependencies.get_current_user — the
    session's active assignment is re-validated against current assignments
    on every call), never remaining authorized merely because an old token/
    frontend cache still names it.

    Multi-role/multi-department task — `department_id` disambiguates WHICH
    assignment to remove when the user holds the same role in more than one
    department (e.g. HOD @ A and HOD @ B). It may be omitted only when the
    user holds that role in exactly one department (or not at all, for
    global roles) — preserves today's single-department callers unchanged."""
    target = await db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    if role == UserRole.SUPER_ADMIN:
        # Removing a Super Admin assignment is the one remove_user_role case that can reduce Super Admins: join the
        # locking protocol (app/core/super_admin_guard.py) before reading the assignments or counting.
        await lock_actor_and_target(db, admin.id, user_id)
        await db.refresh(target)

    assignments = await get_assigned_role_assignments(user_id, db)
    matching = [a for a in assignments if a.role == role]
    if not matching:
        raise HTTPException(status_code=404, detail="This role is not assigned to the user.")

    if department_id is not None:
        row = next((a for a in matching if a.department_id == department_id), None)
        if row is None:
            raise HTTPException(status_code=404, detail="This exact role/department assignment is not assigned to the user.")
    elif len(matching) > 1:
        raise HTTPException(
            status_code=400,
            detail=f"This user holds {role.value} in more than one department — specify which department to remove.",
        )
    else:
        row = matching[0]

    if len(assignments) <= 1:
        raise HTTPException(status_code=400, detail="Cannot remove a user's only assigned role. Assign another role first.")

    if role == UserRole.SUPER_ADMIN:
        # Mirrors update_user's existing "at least one active Super Admin
        # must remain" invariant, counted by ASSIGNMENT (not the legacy
        # scalar column).
        # Same single definition and the same rule as update_user: removing the assignment of an active Super Admin requires
        # at least one OTHER active Super Admin (evaluated under the shared lock, target excluded).
        if await is_active_super_admin(db, user_id) and await count_other_active_super_admins(db, user_id) < 1:
            raise HTTPException(status_code=400, detail="Cannot remove: at least one active Super Admin must remain.")

    await db.delete(row)

    remaining = [a for a in assignments if a.id != row.id]
    if target.role == role and not any(a.role == role for a in remaining):
        # Keep the legacy display field from contradicting the assignment
        # set it's supposed to be consistent with — only reassign it if NO
        # remaining assignment still has this role (e.g. removing HOD @ A
        # while HOD @ B remains must NOT change the legacy `role` field,
        # since the user is still, legitimately, an HOD).
        target.role = pick_default_assignment(remaining, None, None).role

    await db.commit()
    return {
        "message": "Role removed.",
        "assigned_roles": sorted({a.role.value for a in remaining}),
        "assignments": [_assignment_dict(a) for a in remaining],
    }


async def _revoke_user_sessions(db: AsyncSession, user_id: UUID, *, include_ams: bool) -> tuple[int, int]:
    """Revoke the user's active refresh-token sessions inside the caller's transaction. SAP-scoped sessions
    (`scope = 'sap'`) are always revoked; ordinary AMS sessions (`scope IS NULL`) only when `include_ams`.
    Returns (sap_revoked, ams_revoked). Never commits."""
    sap = await db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.scope == "sap", RefreshToken.is_revoked.is_(False))
        .values(is_revoked=True)
    )
    ams_count = 0
    if include_ams:
        ams = await db.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.scope.is_(None), RefreshToken.is_revoked.is_(False))
            .values(is_revoked=True)
        )
        ams_count = ams.rowcount or 0
    return (sap.rowcount or 0), ams_count


@router.post("/users/{user_id}/roles/replace")
async def replace_user_role(
    user_id: UUID,
    body: ReplaceRoleRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    """SAP Phase 1 — Super Admin only. The ONLY way to convert an account into or out of the exclusive
    SAP_ADMIN role (ordinary `remove_user_role` refuses to remove a user's only role, and exclusivity
    forbids adding another role first). Supports ONLY transitions involving SAP_ADMIN.

    Atomic: the whole operation is one transaction — validation (destination department / single-holder
    rules, mirroring add_user_role), removal of every assignment of `from_role`, creation of the
    destination assignment, the legacy `User.role` update, session revocation and the audit record all
    commit together or not at all. The account must hold ONLY `from_role` (legacy role and every
    assignment): an account with additional roles must have them removed first."""
    admin_roles_involved = (body.from_role in SAP_EXCLUSIVE_ROLES, body.to_role in SAP_EXCLUSIVE_ROLES)
    if admin_roles_involved[0] == admin_roles_involved[1]:
        raise HTTPException(
            status_code=400,
            detail="Replace-role supports only transitions into or out of a SAP-exclusive role (sap_admin or sap_finance): exactly one of from_role / to_role must be one.",
        )
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot replace your own role.")

    # Destination role's department rule — identical to add_user_role.
    if body.to_role in _DEPARTMENT_REQUIRED_ROLES:
        if not body.department_id:
            raise HTTPException(status_code=400, detail=f"{body.to_role.value.title()} requires a department.")
        if not await db.get(Department, body.department_id):
            raise HTTPException(status_code=400, detail="The specified department does not exist.")
    elif body.department_id is not None:
        raise HTTPException(
            status_code=400,
            detail=f"{_ROLE_DISPLAY_NAMES.get(body.to_role, body.to_role.value)} is institution-wide and cannot be given a department.",
        )

    # Locking protocol (app/core/super_admin_guard.py): lock the ACTING Super Admin and the TARGET in ascending user-id
    # order (FOR NO KEY UPDATE), re-verify the actor still holds an active SUPER_ADMIN assignment (a concurrent request
    # that committed first may have revoked it), and only THEN read the target's roles and evaluate the preconditions
    # and the last-Super-Admin count. Mutual replacements therefore serialize: one succeeds, the other gets a clean 403.
    await lock_actor_and_target(db, admin.id, user_id)
    held = await lock_and_get_held_roles(db, user_id)   # 404 if the user does not exist (already locked above)
    target = (await db.execute(select(User).where(User.id == user_id).execution_options(populate_existing=True))).scalar_one()
    if held != {body.from_role}:
        raise HTTPException(
            status_code=409,
            detail=f"This account's roles are [{', '.join(sorted(r.value for r in held))}]; replace-role requires it to hold only "
                   f"{body.from_role.value}. Remove any other roles first.",
        )

    if body.from_role == UserRole.SUPER_ADMIN:
        # Same invariant as remove_user_role: at least one active Super Admin must remain. Evaluated UNDER the locks and
        # after the actor re-check, so a concurrent replacement of the same pair cannot invalidate it. Under the protocol
        # the (locked, verified) acting Super Admin is always counted, so this is a defensive check: it can only fire if
        # the protocol is bypassed or the endpoint's authorization changes.
        if await is_active_super_admin(db, user_id) and await count_other_active_super_admins(db, user_id) < 1:
            raise HTTPException(status_code=400, detail="Cannot replace: at least one active Super Admin must remain.")

    # Destination single-holder rule — identical to add_user_role (database index remains the backstop).
    if body.to_role in _SINGLE_HOLDER_ROLES:
        other = (await db.execute(
            select(UserRoleAssignment).where(UserRoleAssignment.role == body.to_role)
        )).scalar_one_or_none()
        if other and other.user_id != user_id:
            holder = await db.get(User, other.user_id)
            raise HTTPException(
                status_code=409,
                detail=f"{_ROLE_DISPLAY_NAMES.get(body.to_role, body.to_role.value)} is already assigned to "
                       f"{holder.full_name if holder else 'another user'}"
                       f"{f' ({holder.email})' if holder else ''}. Remove that assignment first before assigning it to someone else.",
            )

    old_assignments = await get_assigned_role_assignments(user_id, db)
    old_value = {
        "legacy_role": target.role.value,
        "assignments": [{"role": a.role.value, "department_id": str(a.department_id) if a.department_id else None} for a in old_assignments],
    }

    try:
        for a in old_assignments:
            await db.delete(a)
        await db.flush()
        new_assignment = UserRoleAssignment(
            user_id=user_id, role=body.to_role,
            department_id=body.department_id if body.to_role in _DEPARTMENT_REQUIRED_ROLES else None, assigned_by=admin.id,
        )
        db.add(new_assignment)
        target.role = body.to_role
        if body.to_role in _DEPARTMENT_REQUIRED_ROLES and target.department_id is None:
            target.department_id = body.department_id   # home department, as create_user stores for HOD/FACULTY
        # SAP sessions are always revoked. When the account BECOMES an SAP administrator, its ordinary AMS
        # sessions are revoked too: an exclusive SAP administrator must not keep an AMS session.
        sap_revoked, ams_revoked = await _revoke_user_sessions(db, user_id, include_ams=(body.to_role in SAP_EXCLUSIVE_ROLES))
        db.add(AuditLog(
            user_id=admin.id, action="role_replaced", entity_type="user", entity_id=str(user_id),
            old_value=old_value,
            new_value={"legacy_role": body.to_role.value, "assignments": [
                {"role": body.to_role.value, "department_id": str(body.department_id) if body.to_role in _DEPARTMENT_REQUIRED_ROLES else None}]},
            metadata_={
                "source": "POST /auth/users/{user_id}/roles/replace", "from_role": body.from_role.value, "to_role": body.to_role.value,
                "reason": body.reason, "sap_sessions_revoked": sap_revoked, "ams_sessions_revoked": ams_revoked,
            },
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"), role_context=admin.active_role.value,
        ))
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if is_exclusivity_violation(exc):
            raise HTTPException(
                status_code=409,
                detail="Another role change for this user conflicted with SAP Administrator exclusivity; nothing was changed. Please try again.",
            )
        raise HTTPException(
            status_code=409,
            detail="This replacement conflicted with a concurrent change (for example a single-holder role just assigned to someone else); nothing was changed. Please try again.",
        )

    assignments = await get_assigned_role_assignments(user_id, db)
    return {
        "message": "Role replaced.",
        "user_id": str(user_id), "from_role": body.from_role.value, "to_role": body.to_role.value,
        "sap_sessions_revoked": sap_revoked, "other_sessions_revoked": ams_revoked,
        "assigned_roles": sorted({a.role.value for a in assignments}),
        "assignments": [_assignment_dict(a) for a in assignments],
    }


# ── HOD: Add Faculty (BUSINESS_LOGIC.md Section N.2/N.3) ──────────────────────

@router.post("/faculty", status_code=201)
async def create_faculty(
    body: CreateFacultyRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.HOD)),
):
    # Multi-role/multi-department task (this revision) — a multi-department
    # HOD's new faculty must land in whichever department THIS session is
    # currently acting as HOD for, never their scalar `User.department_id`
    # (which, for a multi-department HOD, may not even be one of their
    # actual HOD departments anymore).
    if not user.active_department_id:
        raise HTTPException(400, "Your account has no department assigned; contact an administrator.")

    # Designation-management task — backend-authoritative check against active
    # Designation master-data rows, replacing the previous static Literal.
    designation_check = await db.execute(
        select(Designation).where(func.lower(Designation.name) == body.designation.strip().lower(), Designation.is_active == True)
    )
    designation_row = designation_check.scalar_one_or_none()
    if not designation_row:
        raise HTTPException(400, "Designation is not a currently active option. Please select a valid designation.")

    existing = await db.execute(select(User).where(User.email == body.email))
    if existing.scalar_one_or_none():
        raise HTTPException(409, "This email is already registered.")

    faculty = User(
        email=body.email,
        hashed_password=hash_password(body.email),  # initial password = AVFU email (Section N.2)
        title=body.title,
        first_name=body.first_name,
        middle_name=body.middle_name,
        last_name=body.last_name,
        date_of_birth=body.date_of_birth,
        gender=body.gender,
        mobile=body.mobile,
        designation=designation_row.name,
        address=body.address,
        role=UserRole.FACULTY,
        department_id=user.active_department_id,  # never client-supplied — always the HOD's own active department
        is_active=True,
        is_verified=True,
        must_change_password=True,
    )
    db.add(faculty)
    try:
        await db.flush()
        db.add(UserRoleAssignment(user_id=faculty.id, role=UserRole.FACULTY, department_id=user.active_department_id, assigned_by=user.id))
        # Bulk Upload SMTP timeout fix (this revision) — the credential email
        # is now enqueued into the SAME transaction/commit as the user and
        # role-assignment rows above (transactional outbox pattern), instead
        # of being sent synchronously with a blocking smtplib call after
        # commit. `faculty.full_name` reads plain in-memory attributes set
        # above — no DB round-trip needed before building the message.
        ams_link = settings.AMS_FRONTEND_URL
        enqueue_email(
            db, faculty.email,
            "Your AVFU AMS Faculty Account",
            f"Dear {faculty.full_name},\n\nAn AVFU AMS account has been created for you.\n\n"
            f"AMS link: {ams_link}\nUsername (email): {faculty.email}\nInitial password: {faculty.email}\n\n"
            f"Please log in and change your password immediately and complete your profile.\n\nAVFU Academic Office",
        )
        await db.commit()
    except Exception:
        await db.rollback()
        raise HTTPException(409, "This email is already registered.")
    await db.refresh(faculty)

    return {
        "id": str(faculty.id),
        "message": "Faculty account created. Credential email queued for delivery.",
        "email_queued": True,
    }


# ── HOD: Edit Faculty (own department only) ───────────────────────────────────

@router.patch("/faculty/{user_id}")
async def update_faculty(
    user_id: UUID,
    body: UpdateFacultyRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.HOD)),
):
    """HOD may edit a Faculty member's profile — the same field set Super
    Admin edits via PATCH /auth/users/{id}, minus role/department_id/
    is_active (an HOD can never reassign a faculty's role or department, or
    deactivate them, through this path) and minus abc_id (student-only,
    student-viewable-only). Scoped to the HOD's own ACTIVE department only
    (never a client-supplied department, mirroring create_faculty above),
    and only to a target who actually holds a FACULTY assignment in that
    exact department — never another department's faculty, and never a
    non-Faculty target."""
    if not user.active_department_id:
        raise HTTPException(status_code=400, detail="Your account has no department assigned; contact an administrator.")

    # _user_dict (used for the response below) reads u.department/u.college
    # lazily — every other caller eager-loads them first (see its own
    # comments); db.get() alone would leave them unloaded and raise on an
    # async lazy-load attempt, so they're eager-loaded here too.
    target = (await db.execute(
        select(User).where(User.id == user_id).options(selectinload(User.department), selectinload(User.college), selectinload(User.program))
    )).scalar_one_or_none()
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")

    # Authoritative scope check via UserRoleAssignment (never the legacy
    # User.role/department_id columns — same reasoning as
    # _role_holder_condition: a faculty member may hold other roles/
    # departments too, so only an actual FACULTY assignment in THIS HOD's
    # own active department counts).
    is_faculty_here = (await db.execute(
        select(UserRoleAssignment.id).where(
            UserRoleAssignment.user_id == target.id,
            UserRoleAssignment.role == UserRole.FACULTY,
            UserRoleAssignment.department_id == user.active_department_id,
        )
    )).scalar_one_or_none()
    if not is_faculty_here:
        raise HTTPException(status_code=403, detail="You may only edit Faculty in your own department.")
    # BUSINESS_LOGIC.md AP — one account is shared across departments/colleges: only the HOD of the faculty
    # member's HOME department may edit it; a department that added them from another College/Outstation is read-only.
    if target.department_id != user.active_department_id:
        raise HTTPException(status_code=403, detail="Only the HOD of this faculty member's home department can edit their details.")

    if body.email is not None:
        new_email = body.email.lower()
        if new_email != target.email:
            dupe = await db.execute(select(User).where(User.email == new_email, User.id != target.id))
            if dupe.scalar_one_or_none():
                raise HTTPException(status_code=409, detail="Email already registered.")
            target.email = new_email

    if body.college_id is not None:
        if not await db.get(College, body.college_id):
            raise HTTPException(status_code=400, detail="The specified college does not exist.")
        await validate_department_college_pair(target.department_id, body.college_id, db)

    if body.program_id is not None:
        await validate_program_department_pair(body.program_id, target.department_id, db)

    updates = body.model_dump(exclude_unset=True)
    updates.pop("email", None)
    for field, value in updates.items():
        if value is None and field in _NOT_CLEARABLE_USER_FIELDS:
            continue
        setattr(target, field, value)

    await db.commit()
    # Other-user view (HOD editing a Faculty member) — ABC ID is never
    # included here; `target` is never a student (scope-checked above), and
    # this is never a self-view regardless.
    return _user_dict(target, include_abc_id=False)


# ── Bulk Faculty/User Excel Upload (this revision) ──────────────────────────
#
# Common Excel format, used identically at BOTH upload locations (HOD
# Faculties -> Bulk Upload, Super Admin User Management -> Bulk Upload):
#     First name | Middle name | Last name | AVFU email | Designation |
#     Role | College | Department | Gender | Mobile
# Middle name/Gender/Mobile are optional; every other column is required.
#
# Two separate, authorization-specific endpoints (never a single generic
# unrestricted upload endpoint) share one row-validation helper
# (`_validate_user_bulk_rows`) parameterized by `force_role`/
# `force_department_id` — the HOD endpoint passes both (Role/Department are
# NEVER taken from the file for that path, only checked against them, see
# that function's docstring); the Super Admin endpoint passes neither
# (Role/Department/College come from the file, subject to validation,
# exactly like Super Admin's existing individual `create_user`).
_USER_BULK_COLUMNS = [
    "First name", "Middle name", "Last name", "AVFU email", "Designation",
    "Role", "College", "Department", "Gender", "Mobile",
]
_USER_BULK_REQUIRED_COLUMNS = [c for c in _USER_BULK_COLUMNS if c not in ("Middle name", "Gender", "Mobile")]
_MAX_USER_BULK_BYTES = settings.MAX_FILE_SIZE_MB * 1024 * 1024


def _role_from_label(raw: str) -> Optional[UserRole]:
    """Case-insensitive role resolution against the REAL `UserRole` enum
    ("Faculty"/"FACULTY"/"faculty" all resolve to `UserRole.FACULTY`) —
    never a hard-coded string list, and never accepts a value that isn't an
    actual enum member."""
    key = raw.strip().lower()
    for r in UserRole:
        if r.value == key:
            return r
    return None


async def _validate_user_bulk_rows(
    rows: list[dict], db: AsyncSession, *,
    force_role: Optional[UserRole], force_department_id: Optional[UUID],
) -> tuple[list[dict], list[dict]]:
    """Phase 1 — validates the ENTIRE file against the database with no
    writes of its own. Returns (findings, valid_row_data); if `findings` is
    non-empty the caller must create nothing at all (all-or-nothing, mirrors
    orientation.py's bulk-upload philosophy exactly).

    Each finding is `{"row", "column", "value", "error"}` — a flat,
    row+column-addressable structure (Section 23's explicit requirement),
    not a single bundled message per row; a row with several problems
    produces several findings, since nothing here short-circuits on the
    first failure within a row.

    `force_role`/`force_department_id` (the HOD path): when set, the Excel's
    OWN Role/Department values are still read and validated AGAINST these —
    a mismatch is reported with the exact expected/received values — but the
    value actually used to create the user always comes from these
    parameters, never from the file itself. This is the load-bearing
    security property: a HOD can never use the Excel file to create a
    non-Faculty account or a colleague in another department, exactly
    mirroring `create_faculty`'s own department_id/role handling above.
    When both are `None` (the Super Admin path), Role/Department/College are
    taken from the file, subject to validation — `super_admin` is always
    rejected regardless (see `allowed_roles` below), matching Section 10's
    explicit requirement without inventing a further restriction beyond it.
    """
    designation_names = (await db.execute(select(Designation.name).where(Designation.is_active == True))).scalars().all()
    designation_idx = {d.strip().lower(): d for d in designation_names}

    department_rows = (await db.execute(select(Department.id, Department.code, Department.name))).all()
    department_by_code = {code.strip().lower(): did for did, code, name in department_rows}
    department_names = {did: name for did, code, name in department_rows}

    college_rows = (await db.execute(select(College.id, College.code))).all()
    college_by_code = {code.strip().lower(): cid for cid, code in college_rows}

    existing_emails = {e.lower() for e in (await db.execute(select(User.email))).scalars().all()}

    # Never SUPER_ADMIN through bulk upload, for either path (Section 10) —
    # for the HOD path this is moot (force_role already pins FACULTY), but
    # applying it unconditionally means the same rule can never accidentally
    # diverge between the two call sites. Incharge Academic Cell / DPGS task
    # (this revision) — these two are also excluded from bulk upload: the
    # "exactly one active holder" invariant has no per-row conflict handling
    # in this all-or-nothing bulk path, and Section 53's "no automatic
    # office-holder seeding" is safest served by requiring these two specific
    # roles to always go through the single-user assignment endpoints.
    # SAP Phase 1 — SAP_ADMIN is excluded too: the allowed set is a DENY-list over the enum, so without this
    # a new enum value would be creatable from a file by default. SAP administrators are created one at a
    # time by a Super Admin (create_user / the exclusive-role rules), never in bulk.
    allowed_roles = set(UserRole) - {UserRole.SUPER_ADMIN, *INCHARGE_SCOPE_ROLES, UserRole.DPGS, UserRole.SAP_ADMIN, UserRole.SAP_FINANCE}

    hod_department_label = department_names.get(force_department_id) if force_department_id else None

    findings: list[dict] = []
    seen_emails: dict[str, int] = {}
    row_payload: dict[int, dict] = {}

    for entry in rows:
        row_no = entry["row"]
        v = entry["values"]
        row_findings: list[dict] = []

        def add(column: str, value: str, error: str) -> None:
            row_findings.append({"row": row_no, "column": column, "value": value, "error": error})

        for col in _USER_BULK_REQUIRED_COLUMNS:
            if not v.get(col):
                add(col, v.get(col, ""), f"{col} is required.")

        email_norm: Optional[str] = None
        raw_email = v.get("AVFU email", "")
        if raw_email:
            if not raw_email.lower().endswith("@" + _AVFU_STAFF_EMAIL_DOMAIN):
                add("AVFU email", raw_email, f"Invalid AVFU email address. Must be an @{_AVFU_STAFF_EMAIL_DOMAIN} address.")
            else:
                email_norm = raw_email.lower()

        role_value: Optional[UserRole] = None
        raw_role = v.get("Role", "")
        if raw_role:
            resolved_role = _role_from_label(raw_role)
            if force_role is not None:
                if resolved_role != force_role:
                    add("Role", raw_role, f'Expected "{force_role.value}", received "{raw_role.strip()}".')
                else:
                    role_value = force_role
            elif resolved_role is None:
                add("Role", raw_role, f"'{raw_role}' is not a recognized role.")
            elif resolved_role not in allowed_roles:
                add("Role", raw_role, f'Role "{resolved_role.value}" cannot be created through bulk upload.')
            else:
                role_value = resolved_role

        department_id_value: Optional[UUID] = None
        raw_dept = v.get("Department", "")
        if raw_dept:
            resolved_dept = department_by_code.get(raw_dept.strip().lower())
            if not resolved_dept:
                add("Department", raw_dept, f"Department '{raw_dept}' was not found.")
            elif force_department_id is not None and resolved_dept != force_department_id:
                suffix = f" (expected: {hod_department_label})" if hod_department_label else ""
                add("Department", raw_dept, f"Department does not match the authenticated HOD's department{suffix}.")
            else:
                department_id_value = resolved_dept

        college_id_value: Optional[UUID] = None
        raw_college = v.get("College", "")
        if raw_college:
            resolved_college = college_by_code.get(raw_college.strip().lower())
            if not resolved_college:
                add("College", raw_college, f"College '{raw_college}' was not found.")
            else:
                college_id_value = resolved_college

        designation_value: Optional[str] = None
        raw_desig = v.get("Designation", "")
        if raw_desig:
            resolved_desig = designation_idx.get(raw_desig.strip().lower())
            if not resolved_desig:
                add("Designation", raw_desig, f"Designation \"{raw_desig}\" is not an active designation.")
            else:
                designation_value = resolved_desig

        if email_norm:
            if email_norm in existing_emails:
                add("AVFU email", raw_email, "This email is already registered to an existing AMS user.")
            elif email_norm in seen_emails:
                other = seen_emails[email_norm]
                add("AVFU email", raw_email, f"Duplicate email within the uploaded file (also row {other}).")
                findings.append({
                    "row": other, "column": "AVFU email", "value": raw_email,
                    "error": f"Duplicate email within the uploaded file (also row {row_no}).",
                })
            else:
                seen_emails[email_norm] = row_no

        if row_findings:
            findings.extend(row_findings)
        elif email_norm and role_value and department_id_value and college_id_value and designation_value:
            row_payload[row_no] = {
                "first_name": v.get("First name", "").strip() or None,
                "middle_name": v.get("Middle name", "").strip() or None,
                "last_name": v.get("Last name", "").strip() or None,
                "email": email_norm,
                "designation": designation_value,
                "role": role_value,
                "college_id": college_id_value,
                "department_id": department_id_value,
                "gender": v.get("Gender", "").strip() or None,
                "mobile": v.get("Mobile", "").strip() or None,
            }

    # A row that looked valid in isolation may have been retroactively
    # invalidated once a LATER duplicate-email row was found above — drop it
    # from the create list (mirrors orientation.py's identical handling).
    invalidated_rows = {f["row"] for f in findings}
    for r in list(row_payload):
        if r in invalidated_rows:
            del row_payload[r]

    findings.sort(key=lambda f: (f["row"], f["column"]))
    valid = [row_payload[r] for r in sorted(row_payload)]
    return findings, valid


async def _create_bulk_users(valid_rows: list[dict], db: AsyncSession) -> list[User]:
    """Phase 2 — every row already passed validation; create them, their
    role assignments, AND their credential-email outbox rows all in ONE
    transaction (Section 30's explicit transactional-safety requirement,
    extended by the Bulk Upload SMTP timeout fix's transactional-outbox
    requirement: an EmailOutbox row must never exist without its user, or
    vice versa — both commit together or both roll back together).
    Password/must_change_password mirror `create_faculty` exactly (Section 7
    — the SAME mechanism, not a new one): initial password = the user's own
    AVFU email, hashed; `must_change_password=True` forces a reset on first
    login.

    Credential emails are no longer sent synchronously here (that was the
    root cause of the bulk-upload 504: a single Uvicorn worker blocked for
    the duration of N sequential blocking SMTP sends). Each user's email is
    now enqueued via `enqueue_email` in this same transaction; the
    standalone `app.core.email_worker` process delivers it afterwards,
    entirely outside this request."""
    created: list[User] = []
    for r in valid_rows:
        u = User(
            email=r["email"],
            hashed_password=hash_password(r["email"]),
            first_name=r["first_name"], middle_name=r["middle_name"], last_name=r["last_name"],
            designation=r["designation"], role=r["role"],
            college_id=r["college_id"], department_id=r["department_id"],
            gender=r["gender"], mobile=r["mobile"],
            is_active=True, is_verified=True, must_change_password=True,
        )
        db.add(u)
        created.append(u)
    try:
        await db.flush()
        ams_link = settings.AMS_FRONTEND_URL
        for u in created:
            db.add(UserRoleAssignment(
                user_id=u.id, role=u.role,
                department_id=u.department_id if u.role in (UserRole.HOD, UserRole.FACULTY) else None,
            ))
            enqueue_email(
                db, u.email,
                "Your AVFU AMS Account",
                f"Dear {u.full_name},\n\nAn AVFU AMS account has been created for you.\n\n"
                f"AMS link: {ams_link}\nUsername (email): {u.email}\nInitial password: {u.email}\n\n"
                f"Please log in and change your password immediately and complete your profile.\n\nAVFU Academic Office",
            )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            409,
            "One or more rows conflict with existing data (e.g. a duplicate AVFU Email or Employee ID). "
            "No users were created.",
        )
    for u in created:
        await db.refresh(u)
    return created


def _build_user_bulk_template_workbook() -> io.BytesIO:
    """Shared template-generation logic (Section 26's explicit "avoid
    duplicating the exact same template-generation logic in two unrelated
    places" instruction) — called by BOTH the HOD and Super Admin template
    endpoints below, so the two locations can never silently drift apart
    into two different column sets. Mirrors orientation.py's own
    template-download pattern (one clearly-marked, unimportable example
    row) without sharing code with it — that feature's own template
    generator is left untouched."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "AMS Users"
    ws.append(_USER_BULK_COLUMNS)
    # Marked example row — "EXAMPLE" is never a valid Role/Department/
    # College code, so even if left in by mistake it fails validation
    # loudly ("not a recognized role" / "was not found") rather than ever
    # being silently imported as a real person.
    ws.append([
        "EXAMPLE — DELETE THIS ROW", "", "Do Not Import",
        "example@avfu.ac.in", "<exact active Designation name>", "faculty",
        "<exact existing College code>", "<exact existing Department code>", "", "",
    ])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@router.post("/faculty/bulk-upload", status_code=201)
async def bulk_upload_faculty(
    file: UploadFile = File(...), db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.HOD)),
):
    """HOD bulk upload (Section 8/9's explicit security rules). The
    authenticated HOD's OWN department is authoritative for EVERY row —
    never the Excel file's Department column, and role is always forced to
    FACULTY — never the Excel file's Role column. Both are still validated
    against the file's values so a mismatched row is reported clearly
    (row/column/value/expected), but a mismatch REJECTS THE ENTIRE upload
    rather than silently substituting the correct value, per the explicit
    "AVFU wants the uploaded file itself to be correct" instruction — this
    endpoint never silently corrects a wrong Department/Role."""
    if not user.active_department_id:
        raise HTTPException(400, "Your account has no department assigned; contact an administrator.")

    content = await file.read()
    if len(content) > _MAX_USER_BULK_BYTES:
        raise HTTPException(413, f"File exceeds the {settings.MAX_FILE_SIZE_MB} MB limit.")

    rows = parse_bulk_upload_file(file.filename or "", content, _USER_BULK_COLUMNS)
    findings, valid = await _validate_user_bulk_rows(
        rows, db, force_role=UserRole.FACULTY, force_department_id=user.active_department_id,
    )
    if findings:
        return JSONResponse(status_code=400, content={"success": False, "imported_count": 0, "errors": findings})

    created = await _create_bulk_users(valid, db)
    # Bulk Upload SMTP timeout fix — emails are queued (durably, in the same
    # transaction as the users above), never sent synchronously here, so
    # `emails_queued` is reported instead of a since-removed `emails_sent`/
    # `emails_total` pair that implied delivery had already happened.
    return {
        "success": True, "imported_count": len(created), "filename": file.filename,
        "emails_queued": len(created),
    }


@router.get("/faculty/bulk-upload/template")
async def download_faculty_bulk_upload_template(_: User = Depends(require_roles(UserRole.HOD))):
    buf = _build_user_bulk_template_workbook()
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=ams_users_bulk_upload_template.xlsx"},
    )


@router.post("/users/bulk-upload", status_code=201)
async def bulk_upload_users(
    file: UploadFile = File(...), db: AsyncSession = Depends(get_db),
    user: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    """Super Admin / Academic Admin bulk upload — the same roles already
    authorized for individual `create_user` above, never broadened. Unlike
    the HOD endpoint, Role/Department/College ARE taken from the file
    (subject to validation) — consistent with `create_user`'s own existing,
    unrestricted cross-department/cross-role authority for this role — with
    exactly one Excel-specific carve-out: `super_admin` can never be created
    through bulk upload (Section 10), regardless of what already exists for
    individual creation."""
    content = await file.read()
    if len(content) > _MAX_USER_BULK_BYTES:
        raise HTTPException(413, f"File exceeds the {settings.MAX_FILE_SIZE_MB} MB limit.")

    rows = parse_bulk_upload_file(file.filename or "", content, _USER_BULK_COLUMNS)
    findings, valid = await _validate_user_bulk_rows(rows, db, force_role=None, force_department_id=None)
    if findings:
        return JSONResponse(status_code=400, content={"success": False, "imported_count": 0, "errors": findings})

    created = await _create_bulk_users(valid, db)
    return {
        "success": True, "imported_count": len(created), "filename": file.filename,
        "emails_queued": len(created),
    }


@router.get("/users/bulk-upload/template")
async def download_users_bulk_upload_template(
    _: User = Depends(require_roles(UserRole.SUPER_ADMIN)),
):
    buf = _build_user_bulk_template_workbook()
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=ams_users_bulk_upload_template.xlsx"},
    )
