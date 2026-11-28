"""Seed the first SAP Administrator account

Revision ID: 0071_seed_sap_admin_user
Revises: 0070_revision_requests

Creates ONE SAP Administrator (`SAP_ADMIN`, exclusive: its legacy role and its single role assignment are both SAP_ADMIN) so that a freshly migrated server
can sign in to the SAP Administrator portal.

* Email: `SAP_ADMIN_EMAIL` (default `sapadmin@avfu.ac.in`).
* Password: `SAP_ADMIN_INITIAL_PASSWORD` when it is set; otherwise a random temporary password is generated and PRINTED ONCE in the migration output. No password
  is stored in this file or in version control. The account always has `must_change_password = true`: the first sign-in must replace it.
* Idempotent and never destructive: if an account with that email already exists (any role) NOTHING is changed - its password, role and flags are left exactly as
  they are. Running the migration twice, or on a database where the account was created by hand, is safe.
* Downgrade leaves the account in place (it never deletes a user); the SAP role migration's own downgrade protection (0052) then refuses to remove the role while the
  account exists, as it does for any SAP administrator.
"""
import os
import secrets
import string
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from passlib.context import CryptContext

revision: str = "0071_seed_sap_admin_user"
down_revision: Union[str, None] = "0070_revision_requests"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_DEFAULT_EMAIL = "sapadmin@avfu.ac.in"


def upgrade() -> None:
    email = (os.environ.get("SAP_ADMIN_EMAIL") or _DEFAULT_EMAIL).strip().lower()
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT 1 FROM ams_users WHERE lower(email) = :e"), {"e": email}).first():
        print(f"[0071] an account with the email {email} already exists: left untouched.")
        return
    generated = not os.environ.get("SAP_ADMIN_INITIAL_PASSWORD")
    password = os.environ.get("SAP_ADMIN_INITIAL_PASSWORD") or "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(14)) + secrets.choice("!@#$%") + secrets.choice(string.digits)
    hashed = CryptContext(schemes=["bcrypt"], deprecated="auto").hash(password)
    uid = bind.execute(sa.text(
        "INSERT INTO ams_users (id, email, first_name, last_name, role, is_active, is_verified, hashed_password, must_change_password, created_at, updated_at) "
        "VALUES (gen_random_uuid(), :e, 'SAP', 'Administrator', 'SAP_ADMIN', true, true, :h, true, now(), now()) RETURNING id"), {"e": email, "h": hashed}).scalar_one()
    bind.execute(sa.text(
        "INSERT INTO ams_user_role_assignments (id, user_id, role, department_id, assigned_at) VALUES (gen_random_uuid(), :u, 'SAP_ADMIN', NULL, now())"), {"u": uid})
    print(f"[0071] SAP Administrator created: {email}")
    if generated:
        print(f"[0071] temporary password (shown only now; it must be changed at first sign-in): {password}")
    else:
        print("[0071] the password is the value of SAP_ADMIN_INITIAL_PASSWORD (it must be changed at first sign-in).")


def downgrade() -> None:
    # Never deletes a user. (The 0052 downgrade protection refuses to remove the SAP_ADMIN role while this account exists.)
    pass
