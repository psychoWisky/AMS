"""What a UG STUDENT may see of a published professional-year result - the ONE policy point.

AVFU has not decided what a student sees when a result is withheld (status only? course-wise detail? nothing?). Everything stored (course outcomes, component marks) is
independent of this policy; changing what students see means changing the three settings in `app.core.config.Settings` (or this function), never the data or the
compile / publish code. Staff views never go through here."""
from app.core.config import settings


def student_view_policy(outcome: str) -> dict:
    """-> {"show_status": bool, "show_courses": bool} for a PUBLISHED result with this outcome (`pass`; `withheld` / `repeat_year` = anything still owed)."""
    if outcome != "pass":
        return {"show_status": bool(settings.UG_WITHHELD_SHOW_STATUS), "show_courses": bool(settings.UG_WITHHELD_SHOW_COURSES)}
    return {"show_status": True, "show_courses": bool(settings.UG_PASSED_SHOW_COURSES)}
