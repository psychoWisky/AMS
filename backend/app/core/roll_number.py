"""Configurable roll-number generation: `YEAR-CODE-SEQUENCE` (e.g. `2026-VMK-001`).

  * YEAR   — the first standalone four-digit year in the candidate's Academic
             Year label ("2025-26" -> 2025, "2026-27 (PhD, Phase-I)" -> 2026).
             Never `AcademicCalendar.start_date.year`.
  * CODE   — the Super Admin-configured code for the candidate's College +
             Programme (`ams_roll_number_configs`). Codes may be shared by
             several College + Programme pairs.
  * SEQ    — one counter per (YEAR, CODE) in `ams_roll_number_sequences`,
             independent of any configuration id; zero-padded to a minimum of
             3 digits and allowed to grow past 999.

Existing roll numbers are never read for rewriting — only for sizing the next
number: only values of the exact new shape `YEAR-CODE-<digits>` count (padded
and unpadded suffixes are the same number); legacy shapes are ignored. The
unique indexes on `ams_users.student_roll` / `ams_orientation_candidates.roll_no`
remain the final protection.
"""
import re
from typing import Optional
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.orientation import RollNumberConfig
from app.models.user import User

MIN_PADDING = 3
CODE_PATTERN = re.compile(r"^[A-Z0-9]{1,20}$")
_YEAR_IN_LABEL = re.compile(r"(?<!\d)(\d{4})(?!\d)")
_NEW_FORMAT = re.compile(r"^(\d{4})-([A-Za-z0-9]{1,20})-(\d+)$", re.ASCII)


class RollNumberError(Exception):
    """A prerequisite for issuing a roll number is missing or invalid. Carries
    an HTTP status so callers can surface it as a clear 4xx."""

    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def extract_year(academic_year_label: Optional[str]) -> int:
    m = _YEAR_IN_LABEL.search(academic_year_label or "")
    if not m:
        raise RollNumberError(
            f"Cannot generate a roll number: the Academic Year '{academic_year_label or ''}' does not contain a "
            "four-digit year. Edit the candidate and choose a valid Academic Year.", 422,
        )
    return int(m.group(1))


_SESSION_LABEL = re.compile(r"(\d{4})(?:\s*[-/]\s*(\d{2}|\d{4}))?")


def admission_year_from_session(label: Optional[str]) -> Optional[int]:
    """A student's admission year (`User.admission_year`, the "Session Year") from an Orientation academic-year label.
    Accepted, whole label only: "2026" -> 2026, and an academic session "2025-26" / "2025-2026" / "2025/26" -> 2025
    (its first year), where the second part must be the following year. Anything else (free text, "2025-27", "26")
    gives None (session left unset) rather than a guessed year. Same 1950-2100 range as the Student Profile edit."""
    m = _SESSION_LABEL.fullmatch((label or "").strip())
    if not m:
        return None
    year, end = int(m.group(1)), m.group(2)
    if end is not None and int(end) != (year + 1 if len(end) == 4 else (year + 1) % 100):
        return None
    return year if 1950 <= year <= 2100 else None


def normalize_code(code: str) -> str:
    code = (code or "").strip().upper()
    if not CODE_PATTERN.match(code):
        raise RollNumberError("Code must be 1-20 letters or digits only (no spaces, hyphens or symbols).", 422)
    return code


def format_roll(year: int, code: str, n: int) -> str:
    return f"{year}-{code}-{n:0{MIN_PADDING}d}"


def parse_new_format(roll: Optional[str]) -> Optional[tuple[int, str, int]]:
    m = _NEW_FORMAT.match(roll or "")
    return (int(m.group(1)), m.group(2), int(m.group(3))) if m else None


async def _existing_numbers(db: AsyncSession, year: int, code: str, exclude_user_id: Optional[UUID] = None) -> list[int]:
    prefix = f"{year}-{code}-"
    q = select(User.student_roll).where(User.student_roll.startswith(prefix, autoescape=True))
    if exclude_user_id:
        q = q.where(User.id != exclude_user_id)
    out = []
    for roll in (await db.execute(q)).scalars().all():
        suffix = roll[len(prefix):]
        if suffix.isascii() and suffix.isdigit():
            out.append(int(suffix))
    return out


async def max_existing_suffix(db: AsyncSession, year: int, code: str) -> int:
    return max(await _existing_numbers(db, year, code), default=0)


async def allocate_next(db: AsyncSession, year: int, code: str) -> int:
    """Atomically take the next number for (year, code). The statement inserts
    the counter at (highest existing suffix + 1) when none exists, otherwise
    increments it — never below what existing rolls already use (GREATEST), so
    a manually assigned higher number is always respected. Concurrent callers
    serialise on the counter row until the surrounding transaction ends."""
    start = (await max_existing_suffix(db, year, code)) + 1
    return (await db.execute(text(
        "INSERT INTO ams_roll_number_sequences (year, code, last_value) VALUES (:y, :c, :start) "
        "ON CONFLICT (year, code) DO UPDATE SET "
        "last_value = GREATEST(ams_roll_number_sequences.last_value + 1, EXCLUDED.last_value) "
        "RETURNING last_value"
    ), {"y": year, "c": code, "start": start})).scalar_one()


async def find_active_config(db: AsyncSession, college_id: Optional[UUID], program_id: Optional[UUID]) -> RollNumberConfig:
    if not college_id or not program_id:
        raise RollNumberError("Cannot generate a roll number: the candidate's College and Programme are required.", 400)
    cfg = (await db.execute(select(RollNumberConfig).where(
        RollNumberConfig.college_id == college_id, RollNumberConfig.program_id == program_id,
        RollNumberConfig.is_active.is_(True),
    ))).scalar_one_or_none()
    if not cfg:
        raise RollNumberError(
            "Cannot generate a roll number: no active Roll Number Configuration exists for this College and Programme. "
            "Ask a Super Admin to configure it under Administration → Roll Number Configuration.", 409,
        )
    return cfg


async def find_numeric_equivalent(db: AsyncSession, roll: str, exclude_user_id: Optional[UUID] = None) -> Optional[str]:
    """For a roll in the new format, return an existing different roll that is
    the same YEAR-CODE-number (e.g. `…-7` vs `…-007`), else None."""
    parsed = parse_new_format(roll)
    if not parsed:
        return None
    year, code, n = parsed
    prefix = f"{year}-{code}-"
    q = select(User.student_roll).where(User.student_roll.startswith(prefix, autoescape=True), User.student_roll != roll)
    if exclude_user_id:
        q = q.where(User.id != exclude_user_id)
    for other in (await db.execute(q)).scalars().all():
        suffix = other[len(prefix):]
        if suffix.isascii() and suffix.isdigit() and int(suffix) == n:
            return other
    return None


def canonical_roll_error(roll: Optional[str]) -> Optional[str]:
    """None when `roll` is exactly a `YEAR-CODE-NNN` roll number as the generator
    would write it (4-digit year, upper-case alphanumeric code, sequence padded to
    at least 3 digits with no extra leading zeros); otherwise a user-facing reason."""
    parsed = parse_new_format(roll)
    if not parsed:
        return "Roll number must be in the format YEAR-CODE-NNN (for example 2026-VMK-001)."
    year, code, n = parsed
    if code != code.upper():
        return "The code part of the roll number must be upper-case letters/digits (for example 2026-VMK-001)."
    if n < 1 or format_roll(year, code, n) != roll:
        return "The sequence must be a positive number padded to at least three digits (for example 001, 045, 1000)."
    return None


async def register_manual_roll(db: AsyncSession, roll: Optional[str]) -> None:
    """After a roll is manually assigned in the new format, advance the
    (year, code) counter to at least that number (creating it when absent) so the
    generator can never issue it. Never lowers a counter; other shapes are ignored."""
    parsed = parse_new_format(roll)
    if not parsed:
        return
    year, code, n = parsed
    await db.execute(text(
        "INSERT INTO ams_roll_number_sequences (year, code, last_value) VALUES (:y, :c, :n) "
        "ON CONFLICT (year, code) DO UPDATE SET last_value = GREATEST(ams_roll_number_sequences.last_value, EXCLUDED.last_value)"
    ), {"y": year, "c": code, "n": n})
