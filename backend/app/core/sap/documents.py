"""Shared private document storage for SAP (clearance forms/submissions and offline payment evidence).

KNOWN LIMIT (reviewed, L5): a crash between writing a file and committing its database row leaves an orphan file under UPLOAD_DIR/sap/. There
is no automatic sweeper; orphans are harmless (never served, no row references them) and can be listed by comparing directory names with
`ams_sap_files.id`. Add a periodic sweep if storage growth ever matters. The cleanup script removes SAP files only by recorded ids.

Rules (all enforced here, never in endpoints):
  * private storage under `UPLOAD_DIR/sap/<file_id>/<server-generated name>`; nothing is ever served statically;
  * the stored name is server-generated (`<uuid4 hex>.pdf`) and matched against a strict pattern; client file names are metadata only;
  * files are created exclusively (`xb`): an existing file is never overwritten and a stored file is never deleted by a correction;
  * PDF ONLY (extension, declared content type, real `%PDF-` signature, size limit, structural parse via `app.utils.pdf_merge`).
    Image uploads are deliberately NOT supported: AVFU has not said which proof formats are acceptable and secure image validation
    has not been implemented;
  * SHA-256 is recorded; the metadata row is immutable (migration 0058);
  * reads go through authorized SAP endpoints only: a student reads their own files (and the blank templates), a SAP administrator
    any file, and admin reads are audited by the endpoint."""
import hashlib
import os
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import HTTPException, UploadFile
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.sap import SapFile
from app.utils.pdf_merge import InvalidPdf, inspect_pdf

_STORED_NAME_RE = re.compile(r"^[0-9a-f]{32}\.pdf$")
_ALLOWED_CONTENT_TYPES = {"", "application/pdf", "application/x-pdf", "application/octet-stream"}
_MAX_BYTES = settings.MAX_FILE_SIZE_MB * 1024 * 1024


def _dir(file_id: uuid.UUID) -> Path:
    return Path(settings.UPLOAD_DIR) / "sap" / str(file_id)


def _path(file_id: uuid.UUID, stored_filename: str) -> Path:
    if not _STORED_NAME_RE.match(stored_filename or ""):
        raise HTTPException(500, "Invalid stored file reference.")
    return _dir(file_id) / stored_filename


def safe_display_name(name: str | None) -> str:
    base = os.path.basename((name or "document.pdf").replace("\\", "/"))
    base = re.sub(r"[\x00-\x1f\x7f\"]", "", base).strip()[:200] or "document.pdf"
    return base if base.lower().endswith(".pdf") else base + ".pdf"


async def read_validated_pdf(upload: UploadFile) -> tuple[bytes, str]:
    """Validate an uploaded PDF; returns (bytes, sha256). Raises 400/413 with a clear message."""
    name = (upload.filename or "").strip()
    if os.path.splitext(name)[1].lower() != ".pdf":
        raise HTTPException(400, "Only PDF files are accepted.")
    declared = (upload.content_type or "").split(";")[0].strip().lower()
    if declared not in _ALLOWED_CONTENT_TYPES:
        raise HTTPException(400, "Only PDF files are accepted.")
    data = await upload.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise HTTPException(413, f"The file exceeds the {settings.MAX_FILE_SIZE_MB} MB limit.")
    if not data:
        raise HTTPException(400, "The uploaded file is empty.")
    if not data.startswith(b"%PDF-"):
        raise HTTPException(400, "The file is not a PDF document.")
    try:
        inspect_pdf(data)
    except InvalidPdf as exc:
        raise HTTPException(400, str(exc)) from exc
    return data, hashlib.sha256(data).hexdigest()


def create_file(db: AsyncSession, *, data: bytes, sha256: str, original_filename: str | None, kind: str,
                owner_student_id, uploaded_by) -> SapFile:
    """Write the bytes (exclusive create) and add the immutable metadata row to the caller's transaction. Use inside `upload_scope`
    so the file is removed again if the transaction does not commit."""
    file_id = uuid.uuid4()
    stored = uuid.uuid4().hex + ".pdf"
    directory = _dir(file_id)
    directory.mkdir(parents=True, exist_ok=True)
    with open(_path(file_id, stored), "xb") as f:
        f.write(data)
    row = SapFile(
        id=file_id, owner_student_id=owner_student_id, kind=kind, original_filename=safe_display_name(original_filename),
        stored_filename=stored, content_type="application/pdf", size_bytes=len(data), sha256=sha256, uploaded_by=uploaded_by,
    )
    db.add(row)
    db.info.setdefault("sap_new_files", []).append((file_id, stored))
    return row


def _remove(pairs) -> None:
    for file_id, stored in pairs:
        try:
            _path(file_id, stored).unlink(missing_ok=True)
            _dir(file_id).rmdir()
        except (OSError, HTTPException):  # best-effort cleanup of an UNCOMMITTED file only
            pass


@asynccontextmanager
async def upload_scope(db: AsyncSession):
    """Files created inside the scope are removed again when the scope exits with an error (nothing committed references them).
    The caller must commit inside the scope."""
    db.info["sap_new_files"] = []
    try:
        yield
    except BaseException:
        pending = list(db.info.get("sap_new_files", []))
        await db.rollback()
        _remove(pending)
        raise
    finally:
        db.info["sap_new_files"] = []


def read_bytes(file: SapFile) -> bytes:
    p = _path(file.id, file.stored_filename)
    if not p.is_file():
        raise HTTPException(404, "The stored file is missing on the server.")
    return p.read_bytes()


def file_response(file: SapFile) -> Response:
    data = read_bytes(file)
    name = safe_display_name(file.original_filename)
    return Response(
        content=data, media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


def student_may_read(file: SapFile, student_id) -> bool:
    """A student reads only their OWN files and the blank (ownerless) clearance templates."""
    return file.owner_student_id == student_id or (file.owner_student_id is None and file.kind == "clearance_template")
