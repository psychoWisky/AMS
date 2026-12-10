# Comprehensive Examination fixes — 2026-12-07

## Request (user, with screenshots; not added to the task sheet)
- When the Internal Viva Report goes to HOD or above, it only shows inside the application's View Details, which is confusing. Show it in a separate section on the list (inside the popup, together is fine).
- The Approve button does not go away after clicking Approve.
- Move the "Approved." message to the middle, or else the bottom.

## Built
- "Internal Viva Reports" section for HOD, Incharge Academic Cell, DPGS and Super Admin (`viva_report_status` on `GET /comprehensive-exam/applications`).
- Approve/Revert (application and Internal Viva Report) only for whoever holds the current stage.
- All pop-up messages across AMS now appear at the bottom centre.

## Questions & decisions
None asked yet.

## Round 3 (2026-12-10): Pending label, payment receipt, PhD credits
- Status badge: every `*_pending` status reads "Pending" (was "Ma Pending", "Hod Pending"…).
- Payment receipt is part of the application: Create Application now needs a receipt file (PDF, Word, JPG, PNG; checked by content). `POST /comprehensive-exam/applications` is multipart; `GET /applications/{id}/receipt` is view-only for the student and the approval chain. Migration `0081_comp_exam_receipt`. Older applications have no receipt.
- Credits by level: PhD Major 12 / Minor 6; PG stays 20 / 8 (`CREDITS_REQUIRED`). The required numbers are stored on each application when it is created.

### Questions & decisions
- Q-A. "MA Pending" is Major Advisor pending, HOD pending, etc. — user explained the meaning; built: all pending stages show "Pending".
- Q-B. Receipt: "yeah this is a part of application" (uploaded while creating/submitting it).
- Q-C. File types: "Any extension will support, mention like thesis" (PDF, Word, JPG, PNG; shown on the form).
- Q-D. Approvers see the receipt: "yes view only for everyone in the approval chain".
- Q-E. Credits: "like thesis, for comprehensive student have to have 12 and 6 credit for getting eligible for comprehensive in PhD only" (PG unchanged).
- Q-F. Submit blocked until the receipt is uploaded: yes.

## Round 4 (2026-12-10): Comprehensive tab in the External Examiner pages
- **External Examiners** (Major Advisor) and **Examiner Approvals** (HOD / Incharge / DPGS / VC) now have tabs **Thesis | Comprehensive**. The Comprehensive tab lists the PhD panels for the caller (proposal-ready students, or panels waiting on them); View Details opens the same screen as the Comprehensive page (`components/ui/comprehensive-exam-detail.tsx`, moved out of the page unchanged). No backend change.

### Questions & decisions
- Q-A. What should be in the Comprehensive tab? — "all things can be done from there ... without going deep" (list students there; View Details gives the whole job).
- Q-B. Keep the flow as is? — "keep everything as it is, just show things in the place where it should show" (the external examiner still has no AMS login for Comprehensive; the Major Advisor still uploads the External Viva Report).
