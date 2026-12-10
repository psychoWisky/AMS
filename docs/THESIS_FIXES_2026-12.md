# Thesis fixes + "work to do" indicators — 2026-12

## What changed
- Student no longer uploads a plagiarism report: upload button and the Submit check removed (only % and software name).
- Library plagiarism files (original + AVFU Annexure-V) and the library % show under **2. Student Documents** once the Librarian approves; before that the server hides/404s them (`_librarian_approved`).
- **Generate** Student Declaration now saves the typed % and software name first (`DeclarationIn`); refuses if the software name is empty.
- Student Documents rows show "Accepted: PDF only (.pdf)".
- Student tracking: "Currently pending with: <stage> (names)" above Approval Progress; HOD/DPGS rows show who holds the role (`_stages_with_holders`).
- Work to do: `GET /requests/summary` now returns `action` (requests waiting on you, or returned for correction for students) and `action_total`. Red count badge on sidebar items (dot when collapsed), badge on dashboard tiles, "Needs your action" list on the dashboard, and "New" highlight in the Request Tracker table.
- Thesis was already in the Request Tracker (earlier statement that it was not was wrong).

## Questions & decisions
- Q-A. Remove the "upload your plagiarism report" requirement from Submit? — yes
- Q-B. Show the student both library files once the librarian approved? — yes, both
- Q-C. Generate Declaration saves typed % + software first, refuses if name empty? — yes
- Q-D. File types: show allowed types, or accept more? — "yes and all types should be visible" (built: allowed type shown next to every upload; upload formats themselves unchanged: PDF, thesis file .docx/PDF)
- Q-E. Pending-with line + Request Tracker? — yes, plus any pending thing from any module should show a red dot on the dashboard, link to where to act, and new rows highlighted in tables (built for everything the Request Tracker covers; other modules' own inbox tables are not individually highlighted)
- Q-F. HOD blocker — "without approval of HOD the thesis cannot go further" (no reproducing data given; code path checked, see below)

## HOD blocker — not reproduced
Order is committee members -> Major Advisor (Certificate I) -> HOD. HOD inbox needs the student's `department_id` to equal the HOD's active department; if either is empty the HOD sees nothing. The new "pending with" line shows an empty name list if no HOD holds that department.

## Remuneration bill: appointment number (2026-12-10)
- The Incharge Academic Cell types each examiner's **Appointment No.** in the External Report table (Thesis Approvals); it prints on the bill as "Appointment No. X, dated <date>". `PATCH /thesis/{id}/evaluations/{eid}/appointment-no` (Incharge only, programme scope checked), column `appointment_no` (migration `0082_eval_appointment_no`). Until typed, the bill shows "—".
- Q. Where does the number come from? — "entered manually by the IC academic".
