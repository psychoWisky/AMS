"""Faculty line of the printed letterheads (Registration Card first; PPW, grade card and advisory-committee documents follow).

The faculty is a property of the PROGRAMME (`Program.faculty`, "Veterinary" / "Fishery", set by the Super Admin in Administration), never hard-coded per document.
A programme without one yields None: the document then shows "—" instead of the wrong faculty."""
from typing import Optional

_FACULTIES = ("Veterinary", "Fishery")


def faculty_line(program) -> Optional[str]:
    f = getattr(program, "faculty", None)
    return f"Faculty of {f} Science" if f in _FACULTIES else None
