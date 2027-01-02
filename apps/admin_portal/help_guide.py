from __future__ import annotations

from copy import deepcopy

from apps.core.services.permissions import PermissionService


ADMIN_HELP_SECTIONS = [
    {
        "code": "assessment-checking",
        "title": "Assessment Checking",
        "topics": [{
            "code": "assessment-checking-issuance",
            "title": "Delegated assessment registration and issuance",
            "permissions": ["assessment_checking.delegate"],
            "purpose": "Register scoped assessments and issue unique Letter QR answer sheets for authorized offerings.",
            "check_first": ["Enable Assessment Checking in Configurable Features for the selected tenant.",
                            "Grant the delegated checking permission only to authorized operators. Verify campus and department scope.",
                            "For generated exams, verify the current print release and prepared personalized set assignments.",
                            "ScanDesk uploads originals after results. You can review while waiting. Select the saved batch and use Synchronize Results to retry pending uploads before posting.",
                            "Open Review ScanDesk results to verify recognized responses and save a reason for each review revision.",
                            "Scores are provisional. Confirmed blank and multiple-mark responses earn zero. Verify ambiguous marks against the sheet or authorized evidence, and leave unverified responses unresolved.",
                            "Delegated review does not grant posting access. Only the assigned faculty member can confirm selected scores.",
                            "For grade contests, use View Original Scan with the assessment ID and student number. Historical viewing and holds require separate grants. Review class-wide posting and score change flags in the audit log. Check the receipt and correction history before deciding whether any follow-up is needed.",
                            "After a same-revision print renewal for this campus, use the existing assessment.",
                            "For approved beta use, open Manage ScanDesk beta devices inside the assessment over HTTPS. A scoped delegate can revoke registered devices on that assessment.",
                            "If issuance reports a concurrent update, reload the assessment. Retry only if the student remains eligible.",
                            "Issue one QR sheet per intended copy. Print once at actual size and complete the existing fields by hand. Midterm checking can remain manual."],
            "actions": [{"name": "Register / issue", "does": "Registers the exact key and sitting and issues a student-specific PDF.",
                         "when": "Use for authorized standalone and released examinations.",
                         "avoid": "Keep issued QR sheets private. Print on Letter in portrait at Actual Size (100%) with automatic scaling off. Check the complete footer on the first printed copy. Reissue with a reason for each replacement.",
                         "result": "Retains issuance history. The operation does not post grades."}],
        }],
    },
    {"code": "dashboard", "title": "Admin Dashboard",
     "topics": [{"code": "dashboard-overview", "title": "Scope and pending decisions",
                 "permissions": ["dashboard.read"],
                 "purpose": "Review Tenants, Campus and Users across the top. Below, two equal desktop columns stack independently: academic scope, Grade Correction Queue, CML Change Request and reopen requests on the left; logged-in users, workflow reminders and period locks on the right. On mobile, the left group is followed by the right group in one column; open Menu for the authorized drawer and close it with Close, the backdrop or Escape.",
                 "check_first": ["Confirm tenant, campus and academic scope in the top bar.",
                                 "The logged-in count is distinct active users with live registered sessions; it is a checked-at snapshot. Existing authenticated sessions are reconciled on their next request, including sessions carried over from an earlier release. Open View Logged-in Users for the paginated listing.",
                                 "Pending Grade Correction and CML counts refresh together every 10 minutes while this tab is visible; the reopen card keeps its separate 10-minute refresh. Polling does not extend idle sign-in expiry. Other cards remain page-load snapshots. Use compact labeled pill actions beside card headings for the same authorized destinations, and the Practical Guide pill in the footer. Keyboard focus and native tooltips are available without tooltip JavaScript.",
                                 "Pending Grade Corrections counts distinct pending applications, not changed grade items. Approved windows are not loaded or validated by this dashboard. Use the authorized listing for other statuses; Approved alone does not prove an active window.",
                                 "CML Change Request counts distinct pending requests, not students. Both queues and their pending links use the configured active AY / term with the existing tenant, campus, department and faculty-supervision restrictions. Missing academic configuration displays Unavailable and the active-scope listings return no requests.",
                                 "CML counts and listings are restricted to the campus selected in the top scope bar. Select another authorized campus there to view its requests; page filters cannot expand campus access and each selection rechecks permission.",
                                 "Counts and actions clear when access or scope cannot be verified. Scope changes in other Admin tabs invalidate these cards; reload for a fresh authorized view. Returning to a hidden tab verifies the cards again."],
                 "actions": [{"name": "View Grade Corrections", "does": "Opens pending requests in the active AY / term.",
                              "when": "Inspect pending grade correction applications.", "avoid": "Requires corrections.read; listing access does not grant approval authority.", "result": "Existing scoped review routes and correction-window governance remain authoritative."},
                             {"name": "View CML Requests", "does": "Opens pending class-list change requests for the selected campus in the active AY / term; the link retains its tenant/campus selection and rechecks access.",
                              "when": "Inspect pending add/remove applications.", "avoid": "Requires class_list_change_requests.view; review still needs its separate permission.", "result": "The listing uses the same scope and status as the dashboard count."},
                             {"name": "Review reopen requests", "does": "Opens an eligible pending request for its explicitly assigned reviewer.",
                              "when": "Pending Review is nonzero.", "avoid": "Dashboard visibility does not grant approval authority.", "result": "Existing approval, deadline and reviewer-campus rules apply."}]}]},

    {'code': 'quitizz-configuration',
     'title': 'QuiTizz Configuration',
     'topics': [{'code': 'quitizz-toggle',
                 'title': 'Enable QuiTizz',
                 'permissions': ['system_settings.update'],
                 'purpose': 'Controls tenant availability for Faculty Portal QuiTizz authoring and saved host '
                            'sessions.',
                 'check_first': ['Select the correct tenant.', 'QuiTizz starts OFF.',
                                 'Confirm realtime and shared throttling readiness with operations before rollout. '
                                 'Players recover automatically through HTTP if realtime disconnects.'],
                 'actions': [{'name': 'Configurable Features > QuiTizz',
                              'does': 'Turns QuiTizz ON/OFF for the selected tenant.',
                              'when': 'Enable when authorized employees are ready to author and host.',
                              'avoid': 'Enabling the feature does not grant access.',
                              'result': 'OFF hides navigation and blocks direct routes, public joining, '
                                        'participant state, answers and host gameplay, including connections '
                                        'still being admitted. ON still requires '
                                        'explicit campus-scoped permissions.',
                              'editable': 'Existing system-settings permission is required.'},
                             {'name': 'Configurable Features > Automatic QuiTizz',
                              'does': 'Allows explicit Automatic selection; defaults OFF independently of the main QuiTizz flag. Manual remains the launch default.',
                              'when': 'Enable only after the Phase 3 schema, dedicated scheduler, shared Redis protection and staging acceptance are ready.',
                              'avoid': 'This switch grants no RBAC. Turning it OFF safely pauses active automatic sessions; turning it back ON does not resume them. Confirmed shared-throttle failure also requires authorized resume after recovery.',
                              'result': 'The server owns timing, scoring and ranking. A lost broadcast recovers through HTTP; a throttle outage cannot promise uninterrupted participation.',
                              'editable': 'Existing settings save/audit semantics and system-settings permission apply.'},
                             {'name': 'Existing RBAC administration',
                              'does': 'Assigns faculty_portal.access plus quitizz.manage and/or quitizz.host in '
                                      'the exact tenant and campus. quitizz.view_history is reserved for a '
                                      'future release.',
                              'when': 'Grant to an authorized employee regardless of role name.',
                              'avoid': 'No automatic role or superuser grants; direct DENY takes precedence.',
                              'result': 'Normal authoring and hosting appear only in Faculty Portal. Revoked '
                                        'hosts are denied gameplay on the next HTTP recovery. Realtime carries '
                                        'only recovery signals, even if closing a revoked socket is delayed; '
                                        'idle host connections recheck access within 30 seconds.',
                              'editable': 'Use existing role/user permission administration.'}],
                 'avoid': 'Normal authoring and hosting belong in Faculty Portal. Players use the public '
                          'session QR without a TMP login. Keep host answer-key screens private. Open Projector '
                          'uses the same host permission and scope; only revealed aggregate results and scores '
                          'appear there. QuiTizz uses Powered by TeacherMate+ and Scan. Play. Spark. Win.',
                 'next_step': 'Use Faculty Portal > QuiTizz to create or host an owned definition.'}]},
    {
        "code": "attendance-faculty-cutoff",
        "title": "Faculty Cutoff Processing",
        "purpose": "Publish complete ready faculty attendance and finalize reviewed DTRs while other faculty remain pending.",
        "how_to_open": ["Open Faculty Attendance > Faculty Cutoff Processing after explicit scoped publication authorization.", "If dated reattribution removes the last class, the authorized empty correction DTR can still be reviewed, finalized and printed using its saved faculty-publication department scope. Earlier final revisions remain unchanged.", "Finalization rechecks current source and checker entries. If inputs changed while saving, reload and review the latest evidence; do not assume the earlier version was finalized."],
        "check_first": ["Choose campus, academic year, semester and cutoff dates.", "Review each faculty's own dated classes. Unassigned classes stay in the separate unresolved list and do not hold up other faculty; conflicting dated evidence holds up only identified faculty.", "Current unassignment does not erase saved teaching, publications or DTR history. A department grant cannot publish only part of a faculty's attributed campus attendance."],
        "actions": [{"name": "Publish selected / all ready faculty", "does": "Saves complete attributed attendance in a faculty-owned immutable publication.", "when": "When dated assignments/schedules are ready and recorded exceptions/closures have been reviewed. No separate Present confirmation is needed.", "avoid": "Do not guess historical teaching dates from assignment acceptance or omit expected dated classes. Publication does not finalize a DTR.", "result": "Faculty can review their own published records. Earlier completed faculty remain intact while pending faculty are processed.", "editable": "Requires the explicit faculty_attendance.publish_faculty_cutoff permission; direct DENY applies. Empty eligible lists explain the next step and disable their actions."}, {"name": "Review and finalize eligible DTRs", "does": "Uses the faculty's immutable publication, dated findings, closures and checker entries.", "when": "Separately, after published attendance was available for faculty review and concerns were settled.", "avoid": "Do not finalize automatically after publishing. If a request times out, reload and inspect the saved status before retrying.", "result": "Corrections require republication and a new DTR revision; original publications/finals remain printable history.", "editable": "Existing scoped DTR view/edit/finalize/print permissions apply. Clicking the separate Finalize action saves the reviewed decision; this page has no additional attestation or override control."}],
        "next_step": "Resume the remaining pending faculty after resolving their dated blockers. A later unassignment does not remove an earlier valid saved exception or its deduction; classes on or after unassignment still need reliable dated ownership. Complete-campus publication remains available under its existing separate authority.",
    },
    {
        "code": "faculty-attendance",
        "title": "Faculty Attendance",
        "topics": [{
            "code": "attendance-initial-coverage-print",
            "title": "College Assignments, Attendance and Checklist Paper",
            "purpose": "Save regular schedules in Course Offerings and teaching faculty in Faculty Assignments. Attendance updates automatically from the Effective from date in that operation.",
            "how_to_open": ["Use Course Offerings to change a class schedule or room, or Faculty Assignments to assign, replace, unassign or return faculty. Enter Effective from in the same operation.", "Open the daily attendance list and encode findings. No attendance initialization, coverage adoption or separate one-meeting substitute step is required. Historical diagnostics remain in Attendance Corrections under Administrative diagnostics and historical recovery."],
            "check_first": ["Use the authorized tenant, campus and department. Effective from is the actual teaching change date/time, never an acceptance/import timestamp or a guessed semester start.", "Existing accepted assignments do not need to be saved or verified again each cutoff. Supplementary attendance setup alone does not exclude earlier established classes; actual dated changes and conflicting history remain binding. Save matching schedules and rooms on all linked combined sections before encoding; they remain one class, not guessed separate classes.", "Previously saved findings and publications keep their original faculty and class details. Correct a finding on its attendance card; review and republish/finalize a new version when required."],
            "actions": [{"name": "Save assignment or replacement", "does": "Updates dated attendance automatically, including prepared classes not yet encoded. Temporary replacement and the original faculty's return use Replace Faculty with their own Effective from.", "when": "Within the original Faculty Assignments operation; assignment import includes attendance_effective_at.", "avoid": "Do not create a one-meeting substitute or use initialization/adoption for routine College changes. An unassigned period remains unresolved, not an automatic absence.", "result": "Open the daily list and encode. An already-open old list must be refreshed/reviewed after an academic change.", "editable": "Requires the academic operation's scoped permission; direct DENY remains enforced. Historical recovery tools are secondary diagnostics."}, {"name": "Paper settings / Export XLSX", "does": "Uses A4, Letter, Legal or Long Bond (8.5 x 13 inches), portrait/landscape and 11/12/14 pt text. XLSX shares the printed rows, date batches and saved classroom order.", "when": "Choose settings and Show Checklist, then Print Checklist or Export XLSX.", "avoid": "Genuinely unassigned occurrences are omitted from print/export, not from correction review. Assigned unresolved rows remain visible; blank applicable cells represent default Present unless an exception or applicable closure is recorded.", "result": "Readable date batches and repeated headings, without shrinking the whole page. Formula-looking labels are literal text in XLSX.", "editable": "Print/export requires scoped print permission. Check browser/PDF/printer and Excel layout before operational use."}],
            "avoid": "Do not backdate to semester start without evidence. When changing class days, keep unchanged class slots identifiable; multiple unmatched day changes are blocked rather than guessed, with an error beside Schedule. Absence is an attendance finding; on holidays/suspensions follow the office calendar outside TMP and manually encode Regular faculty as Present and Part-time as Absent, with optional notes. Do not edit the recurring schedule for a holiday.",
            "next_step": "Save the academic change once, then open or resume the daily list and encode. New assigned classes join the prepared list automatically; saved findings keep their history. Matching linked-section schedule edits retain the explicit combined class. On the first attendance day, a date-only schedule edit is allowed for affected classes at or after the verified start time, not earlier classes. Use the attendance card to correct a saved finding; publication and final DTR revisions keep their existing guards.",
        }, {
            "code": "attendance-legacy-meeting-recovery",
            "title": "Exceptional Legacy Meeting Recovery",
            "purpose": "Attach verified dated faculty coverage to an older unresolved meeting without changing coverage dates or saved snapshots. This is not a routine College assignment step.",
            "how_to_open": ["Open Changes Needing Review, then expand Administrative diagnostics and legacy recovery."],
            "check_first": ["Match the meeting ID, course, all linked sections and Asia/Manila class date/time.", "A Verified candidate is shown only when the existing audited service accepts the scoped coverage evidence at class start. Missing/conflicting evidence has no recovery action.", "Recorded attendance, publications, closures, substitutions and unrelated pending reviews remain protected."],
            "actions": [{"name": "Adopt verified dated faculty", "does": "Appends an immutable, audited attribution decision using existing coverage; no new interval is created.", "when": "Only for a verified eligible legacy unresolved meeting after reviewing its evidence.", "avoid": "Do not initialize campus coverage, backdate, unassign/reassign or use this to change recorded attendance.", "result": "Original meeting and frozen round snapshots, coverage boundaries and prior resolved review decisions remain unchanged. Reload the daily list and encode normally; recovery does not mark Present, publish or finalize.", "editable": "Requires scoped manage_coverage and reconcile authority with no effective direct DENY. This exceptional recovery requires an explicit confirmation and nonblank recovery reason; routine optional-note policies are unchanged."}],
            "next_step": "If the candidate is not verified, inspect the stated evidence issue instead of guessing faculty or dates. An unresolved College synchronization marker cannot be overridden with legacy adoption: review the dated Faculty Assignments and linked Course Offerings, including Effective from. Application adoption does not prove a staging repair or browser acceptance.",
        }, {
            "code": "attendance-term-monitoring",
            "title": "AY/Term Attendance Summary and Staff Follow-up",
            "purpose": "Shows expected schedules and teaching attendance hours using default Present minus saved exceptions, with leave/admin/closures separate.",
            "how_to_open": ["From Faculty Attendance, open AY/Term Attendance Summary.", "Choose academic year, semester and today or an earlier as-of date, then Show summary. Filters and View Details load in place when JavaScript is available; Back/Forward restores the selected URL. Normal page navigation remains available without JavaScript."],
            "check_first": ["Confirm tenant/campus and authorized department scope; AC access is restricted to the assigned campus/department.", "Assigned scheduled classes are Present by default. Missing or conflicting dated assignment/schedule evidence is not guessed.", "Latest verified class date is the most recent checked class, not proof that all earlier classes are checked. Paid closure hours are checker-approved paid holiday/suspension/closure time, separate from teaching, leave and AC office hours."],
            "actions": [{"name": "View Details", "does": "Shows dated classes, A/N hours, L/E minutes, verification state and current revision.", "when": "When reviewing a faculty summary or a staff notice.", "avoid": "Do not interpret provisional totals as a finalized payable DTR.", "result": "Supporting attendance evidence within your authorized scope.", "editable": "Read-only; use the existing checker correction workflow to change findings."}],
            "avoid": "Staff A/N notices have no absence limit or automatic penalty. Four late meetings trigger staff follow-up in the calendar month; the memo stays manual. Corrections refresh one current notice and retain attendance history.",
            "next_step": "Resolve genuine source/finding conflicts with the checker; publish attendance and finalize DTR through the existing guarded workflow.",
        }, {
            "code": "attendance-checker-workflow",
            "title": "Prepare, Print, Encode, and Review Classroom Checks",
            "purpose": "Builds a monthly paper checklist directly from authorized Course Offerings and reuses the checker's saved classroom order within each time group.",
            "how_to_open": ["Enable Faculty Attendance in Configuration Management.", "From Faculty Attendance, open Monthly Attendance Checklist.", "Choose one or more Monday–Sunday days, click Add selected days to close the list, then Show Checklist to load schedules. Checklist tips explain the steps; green selection feedback and red semester validation appear as callouts. Existing Monday/Wednesday and Tuesday/Thursday orders are retained. More than 12 selected dates print in separate date batches; review all sheets.", "Academic year, semester, month, days and paper settings return when you revisit the checklist until logout. A new campus/tenant clears them; a changed academic year clears an incompatible semester. Print and export carry the displayed scope and settings.", "On the daily rounds page, use Attendance index to jump to a class by its saved time, course/section and room. Close it to a narrow desktop side tab to give cards more room; reopen it with Attendance index. It starts closed on mobile. Time and Faculty filters work together on cards and index; filtering shows matching classes and retains typed exception values. Faculty names are ordered Lastname, Firstname.", "Daily Records needing attention and Expected classes start collapsed with counts visible. Open their headings to inspect details. Cutoff warnings identify the date, class time, safe dated faculty, sections and room; supporting records group by date then time, with saved revision history."],
            "check_first": ["Confirm tenant, campus, academic year, semester, month, and day group.", "Course Offerings supply the current schedule and room. Use Attendance Corrections only when the checklist flags an ambiguous interpretation or a dated attendance exception.", "Review historical faculty warnings and explicit combined sections without guessing.", "Daily class cards use the saved attendance attribution first, then an exact meeting substitute, then the dated meeting coverage or a single established accepted assignment with no conflicting or explicit dated-change evidence. Missing supplementary coverage alone is not an unassignment.", "For A/N, enter actual missed time only in decimal hours: 1.00 for a full 8:00-9:00 class or 0.50 for half an hour. Do not calculate or copy hours into missed periods. Existing period-based history remains unchanged."],
            "actions": [{"name": "Save Arrangement", "does": "Stores your row order within each time group for the selected semester and day group.", "when": "After arranging rooms with drag or Move Up / Move Down.", "avoid": "Do not use arrangement to alter academic schedules.", "result": "Later monthly previews reuse the revisioned checker-only order.", "editable": "Authorized route managers may save; stale pages must reload."}, {"name": "Print Checklist", "does": "Opens an ink-friendly monthly matrix with selected weekday dates and handwriting space.", "when": "After reviewing correction and faculty-history warnings.", "avoid": "Assigned scheduled classes are Present by default; encode absences, late arrivals, early dismissals and other exceptions.", "result": "A paper checklist is ready for classroom checking.", "editable": "Printing is read-only and separately permission-controlled."}, {"name": "Encode Attendance", "does": "Creates or reopens the selected date's department lists from Course Offerings. If your list is already shown below, click Open Daily Encoding; you do not need to prepare again before every save. Saved attendance is retained.", "when": "After paper checking, record exceptions only. Normal assigned classes need no individual confirmation. Review the inline Records needing attention panel for class/date-specific correction links.", "avoid": "Do not create a duplicate schedule setup or dismiss a blocker as resolution. Ambiguous schedules, conflicting dated faculty and pending history reviews cannot be guessed. A normal blank assigned class is Present.", "result": "Compatible recorded schedule and dated-meeting evidence is reused without changing history; genuine blockers remain visible until resolved.", "editable": "Authorized encoders only; correction and review links require their own permissions. Course Offerings remain the academic source."}, {"name": "Campus Attendance Cutoff", "does": "Reviews one inclusive date range across the entire selected campus and publishes an immutable attendance snapshot only when every expected meeting is complete.", "when": "After every department's daily checks and reconciliations are complete. Use Faculty Assignments for College replacements; unresolved faculty or conflicting linked sections still block publication.", "avoid": "Do not omit expected assigned classes or bypass genuine source/history conflicts. Publication includes normal assigned occurrences without checker findings.", "result": "Faculty can see only their latest published owned records; later corrections require an identified republish.", "editable": "Requires publish authority for every department in the campus scope; no role receives it automatically."}],
            "avoid": "The checklist and cutoff publication do not themselves finalize DTR hours. For holidays/suspensions, follow the office calendar maintained outside TMP: manually mark Regular faculty Present and Part-time faculty Absent through the usual A/N hours entry. Use the exception checker note when applicable. No separate closure action is required; TMP does not infer faculty type or mark attendance automatically. Existing saved closure decisions and DTR history are retained. Prior-period paid-hour policy remains unresolved.",
            "next_step": "Assigned scheduled classes are Present by default. Save only absences, late arrivals, early dismissals and other exceptions. The normal daily screen has exception controls only; there is no Present action. Saved exceptions and stale revisions remain protected. Unassigned classes stay outside faculty hours and do not block unrelated faculty. Concrete conflicting dated/history evidence remains protected. Normal authorized corrections remain available after confirmation. Saved rows show their finding and revision before a correction. To remove a saved hours-based A/N absence, select No absence and include a checker reason; L/E remain only if selected. With no exceptions left the new revision is Present, not erased history. Legacy period findings remain protected. Processing feedback prevents duplicate requests; a timeout is an unknown outcome, so reload and verify class statuses before retrying. Do not assume it failed or saved.",
        }, {
            "code": "faculty-dtr-checker",
            "title": "Review and Finalize Faculty DTR Hours",
            "purpose": "Reviews each faculty's latest published attendance for a cutoff, with separate dated office hours, deductions and leave credits; printing uses saved final DTR revisions.",
            "how_to_open": ["From Faculty Attendance, open Faculty DTR after publishing the ready faculty or campus cutoff."],
            "check_first": ["Choose Cutoff, then Faculty. Faculty selection loads automatically with a Loading DTR modal, then focuses and scrolls to the detail. Faculty choices, numbered surname-first summary and DTR refresh together; Retry / load DTR also works without JavaScript. Each faculty uses their own latest publication. A relevant faculty awaiting publication has an actionable pending state rather than Not Found.", "An account with only a general access role and no published workload is not a DTR choice. Actual scoped AC assignments, dated checker entries and saved/empty correction DTR history remain available.", "Resolve stale attendance, legacy missed periods, mixed A/N plus L/E findings with actual non-overlapping clock intervals, and excess leave credit before finalizing.", "Routine College holiday/suspension attendance is entered manually using the office calendar: Regular Present or Part-time Absent. Checker notes are optional. Previously saved closure decisions remain in historical records; no new closure approval step is needed.", "Normal assigned classes receive scheduled hours by default; saved exceptions override them and combined sections count once. Notes are optional. Removal confirmation and finalization attestation remain required on individual DTR review."],
            "actions": [
                {"name": "Select and review one faculty", "does": "Loads the selected cutoff's faculty choices, summary and latest faculty-owned DTR together without a full page reload when JavaScript is available.", "when": "Choose Cutoff, then Faculty or a faculty name in the summary.", "avoid": "Do not confuse a publication version, checker-entry revision and final DTR revision. A missing checker finding on a safely dated assigned class means Present; unresolved dated evidence is never guessed.", "result": "One detail table defaults to the latest saved final. Choose an earlier saved version for read-only viewing/printing, or Open current review / corrections to edit current records. Pending changes remain clearly identified; saved print values do not change. Rapid selections keep the latest response. Errors restore the prior selection and permit retry; unsaved entries require an explicit discard before navigation.", "editable": "Requires DTR view authority over the faculty's complete saved department scope; direct DENY applies."},
                {"name": "Save dated checker entry", "does": "For admin hours, add/edit Date + Admin hours rows, or select dates and apply the same decimal hours, then Save all entries. Leave/other deductions retain dated entries. Department is derived internally, not selected.", "when": "Use a date within the inclusive cutoff after checking the paper record and authorized office hours.", "avoid": "Do not invent a department when saved scope is ambiguous, or add a second early-dismissal deduction; use Correct E and republish attendance.", "result": "Batch admin saves are atomic; retries do not add duplicate hours. Row errors retain entered dates/hours; Remove saves a zero-hour revision. Corrections retain the original department. Missing/ambiguous evidence gives a specific error with no save.", "editable": "Existing scoped DTR edit, AC assignment and revision checks apply."},
                {"name": "Remove active checker entry", "does": "Appends a zero-hour revision without deleting dated history.", "when": "Open Remove beside an active entry and explicitly confirm after checking the paper record.", "avoid": "A removal after finalization does not change the historical final; review and finalize another DTR revision.", "result": "The current row becomes Removed and earlier revisions remain in history; AJAX and normal submit are supported.", "editable": "Requires scoped DTR edit permission; direct DENY overrides it."},
                {"name": "Finalize DTR", "does": "Freezes reviewed hours, daily grid, publication and checker attestation as an immutable final revision.", "when": "After faculty review and all of this DTR's blockers are resolved.", "avoid": "This is hours for Accounting review, not peso computation or inferred leave/holiday policy.", "result": "The latest final is the main printable version; subsequent corrections append a new reviewed final.", "editable": "Existing scoped finalization, current evidence and stale-fingerprint guards apply."},
                {"name": "Print latest / previous final", "does": "Prints the latest saved final by default. The individual portrait DTR groups saved teaching by class/linked sections/schedule, shows every cutoff date and weekday, and separates the Admin Hours date matrix, legend, saved computation and signatures. Larger workloads continue with repeated headers. Previous final DTR versions lists earlier authorized snapshots separately.", "when": "Use the main latest-final print button, or deliberately select an older R# from history.", "avoid": "An unfinished draft never replaces saved final payable totals. Date cells show credited hours before saved deductions; do not deduct their exception markers again. Size/Units or approver names absent from historical evidence are not inferred from current records.", "result": "Individual and checker-summary final hours come from immutable saved snapshots; pending rows remain clearly marked. Valid same-date Admin entries aggregate once; Department is not selected for printing.", "editable": "Each saved final's tenant/campus/department print authority is checked separately."},
            ],
            "avoid": "No wage rates, inferred pay basis, automatic calendar-wide holiday credits, payroll rounding policy, or prior-period adjustment rule is applied. A finalized print separates teaching, AC admin, and deductions/leave; any printed rounding bridge changes display only.",
            "next_step": "For field-validation errors, correct the highlighted input. For timeout/network/non-JSON outcomes, reload the cutoff and inspect saved entry/final status before retrying; do not assume success or failure. Print the latest final by default; use Previous final DTR versions for historical prints. Existing AC summaries and legacy saved-hour compatibility remain scoped.",
        }],
    },
    {
        "code": "departmental-exam-contributors",
        "title": "Departmental Exam Contributor Rosters",
        "topics": [
            {
                "code": "contributor-monitoring",
                "title": "Initialize, Synchronize, and Monitor Contributions",
                "purpose": "Provides exact-responsibility aggregate monitoring without exposing any contributor question content.",
                "how_to_open": ["Open Departmental Exam Builder in the Admin Portal.", "Choose Faculty Contribution Status.", "For new Automatic cycles follow: Cycle defaults, Course configuration, Optional exam structure, Prepare/open contributions, Monitor submissions, Generation status, then Release/print. Prepare Faculty Contributions remains the cycle-level bulk action. It selects only visible Ready rows, and filtering clears hidden selections before the signed review. Configuration Ready does not confirm opening eligibility.", "DEPTAL is a classification, not a readiness result. With Structured Case/Scenario Exam Lifecycle enabled, an eligible Automatic Included DEPTAL unit with no prior blueprint or history displays No Sections — default (created on Open). Readiness GETs do not save it; authorized Open creates and freezes it atomically. Configurators may instead save optional sections before Open. No Sections continues to allow Cases and standalone questions in the implicit section; no standalone-only restriction is introduced.", "Existing exams remain classification-unconfirmed until explicitly classified. First Open freezes classification. Open cycles are the default; use Draft setup or Past / Closed for other cycles. Exam Readiness remains the pre-cycle assignment report, not a cycle-status list."],
                "check_first": ["The governing cycle and course contribution must be Open.", "Only exact course configurators may initialize or synchronize; an assigned reviewer receives monitoring only.", "Manage Cycles alone does not grant contributor monitoring.", "Duplicate prevention covers the primary grouped course and equivalent members in this cycle. Only accepted questions use quota; a duplicate-free count does not prove section/campus/whole-Case feasibility. Under Automatic Sufficient Pool, Blocked Drafts release reservations while their content remains stored; valid reactivation must reacquire identities and may stop on a conflict. Legacy collision preflight is read-only and reports only record IDs/counts; resolve actual collisions explicitly without rewriting Submitted history."],
                "actions": [
                    {"name": "Enable contribution deadline email reminders", "does": "Enables a private, consolidated Question Bank email per eligible faculty member and Manila deadline date.", "when": "In Configurable Features, enable the tenant setting after Departmental Exam Builder is enabled; schedule the daily command only through a separately approved operations gate.", "avoid": "Do not treat the setting as proof that scheduling or SMTP is active. The email omits course and campus details and never changes contributor status.", "result": "When scheduled, eligible faculty with pending editable Drafts are reminded at or after 9:00 a.m. on the preceding Manila calendar day.", "editable": "Only authorized Configurable Features managers may change the setting."},
                    {"name": "Enable Reuse My Previous Questions", "does": "In Configurable Features, turn on Reuse My Previous Questions for the tenant after the Departmental Exam Builder is enabled.", "when": "Use the authorized settings page when faculty should copy their own earlier Submitted questions into an editable Draft of the exact same course.", "avoid": "This setting does not share Cases or permit copying another contributor's questions. Faculty still need current destination and source-campus permissions.", "result": "Eligible faculty see the reuse link in an editable Question Bank Draft; disabling the setting hides the link and denies direct reuse requests.", "editable": "Only users already authorized to manage Configurable Features may change this tenant setting."},
                    {"name": "Initialize Roster", "does": "Creates one contribution per grouped course and eligible faculty, preserving every concrete assignment/campus source.", "when": "Use this explicit POST for a course that was already Open before Stage 5; future Open transitions initialize automatically.", "avoid": "Do not use roster actions as a manual authorization bypass.", "result": "Valid sources create Active Drafts; an empty result is still recorded as initialized.", "editable": "The action is idempotent and never deletes contribution history."},
                    {"name": "Synchronize Roster", "does": "Reevaluates active users, tenants, campuses, offerings, accepted assignments, exact Faculty Portal permission, and direct denies source by source.", "when": "Use it after official teaching-assignment changes.", "avoid": "Do not expect one denied campus to invalidate an independently authorized campus source.", "result": "Drafts become Blocked only after the final qualifying source is lost and may reactivate when a valid source returns; Submitted records remain historical.", "editable": "Sources are marked current or invalid and retained as history."},
                    {"name": "Monitor Completion", "does": "Shows contributor identity, quota, saved count, progress, workflow/roster status, deadline, overdue state, and valid/invalid source counts.", "when": "Use it for operational follow-up within your exact responsible-department or assigned-reviewer scope.", "avoid": "Question text, choices, answers, fingerprints, and import previews are intentionally unavailable.", "result": "You receive aggregate progress only.", "editable": "Monitoring is read-only."},
                    {"name": "Print All Draft Contributions", "does": "Prints every Draft contribution in one selected authorized cycle, grouped and numbered by sorted course, then adds a numbered three-column Draft Summary by Faculty with distinct course-contribution counts.", "when": "Use it for cycle-wide Draft follow-up without relying on the current browser rows.", "avoid": "Submitted and Exempt records are excluded, and no question or answer content is retrieved for display.", "result": "Courses are ordered by code/title; the non-splitting faculty footer is ordered case-insensitively by last name then first name and collapses responsively on narrower screens.", "editable": "The report is GET-only and read-only."},
                    {"name": "Print Faculty Submission Summary", "does": "Prints a numbered faculty summary for one selected cycle across the viewer's complete authorized Contributor Monitoring campus scope, counting distinct Draft and Submitted course contributions.", "when": "Use it to compare submission totals inside the current tenant and exact campus/exam-department authority.", "avoid": "Do not treat a contributor's displayed Default Campus as a report filter or treat Courses as question count.", "result": "Each faculty row shows Default Campus (or Not set), Draft, Submitted, and Courses totals; Exempt, out-of-scope campus, and unauthorized records are omitted.", "editable": "The report is GET-only and read-only."},
                    {"name": "Automatic Generation Readiness", "does": "Opens the same seven-column management report on screen and print: sequential row number, course, offered campuses, narrow Final items, monitoring Contribution Progress, one generation status, and bulleted actions.", "when": "Use it before or after the deadline. Progress compares Submitted question volume with effective quota times distinct offered campuses; it is monitoring only, not the generation minimum. The end-of-report summary counts only the currently rendered authorized rows by their displayed status. Initialize a roster labeled not initialized; Synchronize only an initialized roster whose eligible Faculty list changed while intake is Open and before its effective deadline. For Closed or expired intake, an authorized Automatic generation manager may open a reasoned correction window with a future deadline; selected Submitted contributors receive a new Draft while their original submission remains historical.", "avoid": "Do not treat progress, aggregate sufficiency, or the status summary as proof that exact Set A/B generation is feasible. The report does not run the exact solver; authoritative generation still applies unique-question, campus-policy, minimum-overlap, exact item-count, and Set A/B checks. The 30/50/20 difficulty mix is a preferred target and a mismatch alone does not block Automatic generation.", "result": "One of EXACT FEASIBILITY PENDING, WAITING FOR DEADLINE, NEEDS QUESTIONS, FACULTY INCOMPLETE, BLOCKED, GENERATED, or EXEMPT, plus concise action bullets and matching summary counts. Generated rows show the preferred target, actual Set A and Set B difficulty counts, and a warning when they differ.", "editable": "Both screen and print are GET-only, aggregate-only, and never start generation."},
                    {"name": "Resolve Blocked Draft", "does": "Records an immutable reason, resolver, time, contribution revision, roster revision, blocked episode, and source-evidence snapshot for one current Blocked Draft.", "when": "Use it only after explicit operational review of a contributor who is no longer currently required.", "avoid": "Resolution does not submit, delete, transfer, or make Draft questions eligible, and a later Active episode requires Final Submission again.", "result": "The exact current blocked episode can satisfy contribution-close readiness while its evidence remains current.", "editable": "Resolution evidence is immutable; a later blocked episode receives a separate event."},
                    {"name": "Correct a reviewer Case after reopening", "does": "Keeps the current reviewer Case attached to returned contributor Drafts, including after their last copied member is deleted.", "when": "Reopen the Automatic grouped unit with a reason and future deadline, return the selected Submitted contribution, then direct its owner to the reviewer Case in Question Bank. The owner can edit or replace only their current questions, choose replacement position and submit before the new deadline.", "avoid": "Do not use standalone replacements to bypass an incomplete reviewer Case. An empty or one-question correction Case blocks authoritative readiness; its prior generated and released revisions remain historical.", "result": "After the new deadline and successful readiness, generation can create a replacement revision. Release its Questionnaire and Answer Key separately. No in-app approval step is involved.", "editable": "Only the authorized owner's current Draft questions during the correction window."},
                    {"name": "Stage 6 Blueprint", "does": "Configures No Sections or exact ordered sections and displays aggregate campus, difficulty, section, contributor, scenario, and two-set feasibility readiness.", "when": "Use it after contribution is Closed.", "avoid": "Configurator pages never display Submitted question content or confidential scenario text.", "result": "The course is READY only when every hard margin and atomic scenario constraint is feasible.", "editable": "Structure is versioned and auditable before the later generation lock."},
                    {"name": "Confidential Review", "does": "Lets the exact assigned eligible reviewer classify Submitted questions into sections and create textual ordered scenarios. Supported scientific notation in Question Text and Choices A-D renders from the unchanged escaped Submitted content.", "when": "Use it after the Configurator saves the Stage 6 blueprint.", "avoid": "Do not copy question, answer, scenario, or potential-set content into broad monitoring or audit metadata.", "result": "Placements and scenarios remain separate overlays; Submitted questions are unchanged.", "editable": "Reviewer overlay changes are audited during the approved pre-lock lifecycle."},
                    {"name": "Generate Sets", "does": "Atomically creates confidential immutable Set A and Set B snapshots from the exact READY input fingerprint and current generation revision.", "when": "Use it only as the assigned eligible reviewer after aggregate readiness is READY.", "avoid": "Do not navigate away while the indeterminate generation message is active, and do not copy generated question or answer content into broad records.", "result": "Both sets persist together with exact quotas, minimum overlap, proportional balance, and soft contributor balancing; stale requests fail with a conflict and duplicate tokens reuse the existing result.", "editable": "Regenerate requires a confidential reason and supersedes rather than rewrites the prior revision. Approval and lock are not yet available."},
                ],
                "avoid": "Do not request or copy confidential question content through administrative monitoring.",
                "next_step": "After aggregate readiness is READY, the assigned reviewer may use Generate Sets. Review the immutable Set A and Set B revision; Approve/Lock remains a separately gated Stage 6C workflow.",
            }
        ],
    },
    {
        "code": "start",
        "title": "Start Here",
        "summary": "Confirm your working scope before opening or changing school records.",
        "topics": [
            {
                "code": "dashboard-scope",
                "title": "Dashboard and Active Scope",
                "audience": "All Admin Portal users",
                "permissions": ["dashboard.read", "admin_portal.access"],
                "purpose": "Shows the records and alerts available for the selected school, campus, academic year, and term.",
                "menu_path": "Admin Portal -> Dashboard",
                "steps": [
                    "Open Dashboard from the left navigation.",
                    "Check the tenant and campus selectors in the top bar.",
                    "Confirm the academic year, term, and active grading period shown on the page.",
                    "Open the relevant alert or queue before taking action.",
                ],
                "check_first": [
                    "Confirm the tenant and campus shown at the top of the page.",
                    "Confirm the active academic year, term, and grading period.",
                    "Read pending alerts before starting setup or review work.",
                ],
                "actions": [
                    {
                        "name": "Change Scope",
                        "does": "Loads records for another permitted tenant or campus.",
                        "when": "Use it before working on another branch.",
                        "avoid": "Do not assume the previous page's campus is still selected.",
                        "result": "Lists, forms, counts, and reports refresh for the selected scope.",
                        "editable": "No school record is changed.",
                    },
                    {
                        "name": "Open Alert or Queue",
                        "does": "Opens the related submissions, reopen requests, corrections, or monitoring page.",
                        "when": "Use it when a dashboard item needs action.",
                        "avoid": "Do not approve an item from its count alone; open and review it.",
                        "result": "The full record and available actions are displayed.",
                        "editable": "Nothing changes until an action is submitted.",
                    },
                ],
                "avoid": "Do not create, approve, import, or print records under the wrong campus or term.",
                "next_step": "Open the work area named in the alert or continue with the required setup.",
            },
        ],
    },
    {
        "code": "academic-setup",
        "title": "Academic and Class Setup",
        "summary": "Prepare the records that must exist before faculty can receive and grade classes.",
        "topics": [
            {
                "code": "academic-records",
                "title": "Academic Years, Terms, Courses, Sections, and Scheduled Classes",
                "audience": "Campus administrators and authorized academic-record staff",
                "permissions": [
                    "academic_years.read",
                    "terms.read",
                    "courses.read",
                    "sections.read",
                    "offerings.read",
                ],
                "purpose": "Builds the school structure used by enrollment, faculty assignments, grading, and reports.",
                "menu_path": (
                    "Admin Portal -> Organization, then Admin Portal -> Academics "
                    "(Academic Years, Terms, Courses, Sections, and Course Offerings)"
                ),
                "steps": [
                    "Set the correct tenant and campus in the top bar.",
                    "Open Organization to verify the campus, department, and program records.",
                    "Open Academics and complete Academic Years, Terms, Courses, and Sections.",
                    "Open Academics -> Course Offerings, choose a scope, and click Filter to load records. Search by course, section, schedule or faculty name.",
                    "Use Add Offering to create the scheduled class.",
                    "Review the saved offering before proceeding to enrollment and faculty assignment.",
                ],
                "check_first": [
                    "Check for an existing record before creating another one.",
                    "Confirm the campus, academic year, term, department, and program.",
                    "For a scheduled class, confirm its course and section.",
                    "Area Chairmen may review active Course Offerings across sibling academic areas under the same campus College division; this does not expand their authority on other pages.",
                ],
                "actions": [
                    {
                        "name": "Add",
                        "does": "Creates a new academic or class record.",
                        "when": "Use it only when the correct record does not already exist.",
                        "avoid": "Do not create a second record to correct a spelling or mapping error.",
                        "result": "The new record becomes available to later setup pages.",
                        "editable": "Authorized users may edit it while governance rules allow.",
                    },
                    {
                        "name": "Edit",
                        "does": "Corrects the selected record without replacing its history.",
                        "when": "Use it for a wrong name, date, mapping, room, or status.",
                        "avoid": "Do not change a record to represent a different class.",
                        "result": "Pages using that record show the updated information.",
                        "editable": "Yes, subject to permissions and linked-record safeguards.",
                    },
                ],
                "avoid": "Do not deactivate a record that is still used by active classes or gradebooks.",
                "next_step": "Create the scheduled classes, enroll students, and assign faculty.",
            },
            {
                "code": "people-and-classes",
                "title": "Students, Enrollment, and Faculty Assignments",
                "audience": "Registrar staff, campus administrators, and authorized coordinators",
                "permissions": [
                    "students.read",
                    "enrollment.read",
                    "faculty_assignments.read",
                    "faculty_assignments.import",
                    "student_enrollment_query.read",
                ],
                "purpose": "Places the correct students and faculty member in each scheduled class.",
                "menu_path": (
                    "Admin Portal -> Students -> Students; Admin Portal -> Enrollment -> Enrollment; "
                    "Admin Portal -> Academics -> Faculty Assignments"
                ),
                "steps": [
                    "Open Students -> Students and confirm that the student record exists.",
                    "Open Enrollment -> Enrollment and click Filter to load records. Use Find for the section or offering, and Add Enrollment to link a student to the correct offering.",
                    "Open Academics -> Faculty Assignments and assign the correct faculty member.",
                    "Confirm that the assignment is active, then obtain faculty acceptance or authorized administrative confirmation.",
                ],
                "check_first": [
                    "Confirm the student or faculty account belongs to the selected campus.",
                    "Confirm the class, section, academic year, and term.",
                    "Check existing enrollment or assignment rows before adding another.",
                ],
                "actions": [
                    {
                        "name": "Enroll or Assign",
                        "does": "Links a student or faculty member to the selected class.",
                        "when": "Use it after the scheduled class and account records are correct.",
                        "avoid": "Do not assign faculty to a class from another campus or term.",
                        "result": "The class appears in the appropriate operational list.",
                        "editable": "It may be updated or deactivated by authorized users.",
                    },
                    {
                        "name": "Unassign or Deactivate",
                        "does": "Stops an active assignment or record from being used.",
                        "when": "Use it when the load or enrollment is officially withdrawn.",
                        "avoid": "Do not use it simply to hide a temporary problem.",
                        "result": "The record remains traceable but is no longer active.",
                        "editable": "Reactivation depends on the page and current governance state.",
                    },
                    {
                        "name": "Bulk Import Faculty Assignments",
                        "does": "Stages and confirms Faculty Assignment CSV rows from Tools -> Bulk Imports.",
                        "when": "Use it for reviewed class loads that already have valid faculty accounts and course offerings.",
                        "avoid": "Do not assume an imported assignment activates an inactive faculty account or grants portal access.",
                        "result": "Valid active or inactive Faculty accounts may be assigned; account status remains unchanged.",
                        "editable": "The importer creates assignments only and keeps existing scope, duplicate, and row-error safeguards.",
                    },
                ],
                "avoid": "Do not treat a pending faculty assignment as an accepted, reviewable gradebook.",
                "next_step": "Ask faculty to review and accept their assigned classes, or use the authorized administrative confirmation process when institutionally appropriate.",
            },
        ],
    },
    {
        "code": "departmental-exam-builder",
        "title": "Departmental Exam Builder",
        "summary": "Create examination cycles, manage faculty contribution, prepare Stage 6 readiness, and generate confidential immutable Set A and Set B revisions.",
        "topics": [
            {
                "code": "departmental-exam-course-control",
                "title": "Exam Cycles and Included or Exempt Courses",
                "audience": "Authorized exam-cycle managers, course configurators, and assigned reviewers",
                "permissions": [
                    "departmental_exams.manage_cycles",
                    "departmental_exams.configure",
                    "departmental_exams.review_generate",
                ],
                "purpose": "Creates a tenant examination-cycle snapshot and lets one responsible exam department operate each grouped course examination shared across every listed campus where that course is offered.",
                "menu_path": "Admin Portal -> Departmental Exam Builder",
                "steps": [
                    "Use Overview / Exam Cycles to create the Midterm or Final examination cycle. The cycle snapshots active offerings and groups them by course.",
                    "Use Manage Course Exams to review only courses within your exact current exam responsibility. Row actions follow lifecycle: Configure course for incomplete setup; Review and open only when opening confirmation is available; View configuration and Monitor submissions after Open; and View preserved configuration or Generation status for history. Prepare Faculty Contributions remains the cycle-level bulk action. Configuration Ready does not confirm opening eligibility. Ready, Blocked, Already open, Preserved history, and Exempt badges include text as well as color and remain separate from the DEPTAL classification. One grouped examination is shared across its listed campuses; it is not one examination per campus.",
                    "Administer controls responsibility and Included/Exempt management. Assigning an Exam Department does not automatically assign that department's Area Chair and does not grant any permission. Automatic Generation may have no responsible department and uses no course reviewer; Manual Review requires an active responsible department and an explicitly selected eligible reviewer. Existing RBAC and assignment policy remain authoritative across every participating campus.",
                    "Leave a course Included when it will use the departmental examination workflow.",
                    "Choose Exempt only while the cycle is Draft, select the approved category, and enter a specific reason. A saved exam configuration is preserved but dormant; configuration alone does not block Exempt.",
                    "Use Restore to Included only while the cycle is Draft when an exemption must be reversed. Restore preserves the saved configuration, does not use the Exempt-only faculty contribution or question blocker, and revalidates the reviewer assignment.",
                    "On Configure Examination Cycle, authorized cycle managers may set independent 50-75 count defaults, a cycle-wide contribution deadline, and contributor instructions. Review the confirmation page, then use Apply defaults; its short-lived signed POST submits directly to the apply action without putting instructions or reasons in links.",
                    "On Course Examination Configuration, authorized exact-responsibility users may inherit each cycle default or set an intentional course override, then record coverage and optional instructions. Effective values show DEFAULT, OVERRIDE, or NOT CONFIGURED. Removing a deadline override restores the cycle deadline, or NOT CONFIGURED when the cycle has none. With Structured Case/Scenario Exam Lifecycle enabled, an Automatic Included consistently configured DEPTAL unit that is entirely never-opened Draft, has no blueprint or incompatible activity, and satisfies every other opening requirement displays No Sections — default (created on Open). GET/readiness does not create it. Single-course or signed bulk Open revalidates under lock, creates exactly one primary-owned No Sections blueprint, records its default origin and final-item count, then uses authoritative validation and permanently freezes the structure in the existing transaction. Existing explicit, conflicting, alias-owned, invalid, frozen, generated, released, contributed, rostered, or historical units are never defaulted or replaced. Optional sections remain configurable before Open, and Cases remain permitted in No Sections' implicit section.",
                    "Use the contribution Close POST only after the explicit roster is current, every currently required Active contributor is Submitted, and every Blocked Draft has current immutable resolution evidence. Close preserves all Submitted questions and prevents later normal Stage 5 mutation.",
                    "From Faculty Contribution Status, open Automatic Generation Readiness and select one authorized cycle. Review the seven shared screen/print columns, beginning with sequential No. and including monitoring-only Submitted volume over effective quota times distinct offered campuses, one Automatic Exam Generation Status, and bulleted Action Needed. The Report Summary counts only rendered authorized rows by that existing displayed status. Initialize a roster labeled not initialized; Synchronize only an initialized roster whose eligible Faculty list changed while intake is Open and before its effective deadline. For Closed or expired intake, an authorized Automatic generation manager may open a reasoned correction window with a future deadline; selected Submitted contributors receive a new Draft while their original submission remains historical. The report works before the deadline and never starts processing or exposes confidential questions.",
                    "The scheduled Automatic deadline processor isolates each grouped examination in its own time-bounded process. A time limit displays as Automatic generation exceeded the per-course processing time limit and requires administrator review; the batch continues with later courses and preserves that Closed terminal result. Restore remains subject to its existing policy. A justified Automatic correction may reopen after expiry; processing resumes after the new deadline and checks readiness again.",
                    "Automatic SUFFICIENT_POOL excludes unresolved Blocked Drafts with warnings and uses only eligible Submitted questions. Strict contributor policy and Manual behavior still require resolution. Every section must satisfy its exact quota using whole Cases and standalone questions; one section's surplus cannot fill another's shortage. After the deadline, use a reasoned correction window when the same examination requires contributor fixes; generation still applies the frozen section and Case rules.",
                    "An authorized Automatic generation manager may reopen an Open or Closed grouped unit, including after expiry, with a reason and future deadline. The manager may select current Submitted contributors to return to Draft through historical successor copies; unfinished Drafts may also be completed where retained eligibility proof permits it. If an affected Admin Case includes another editable Draft, complete that Draft's submission before reopening another member of the Case. The workspace is labeled Reopened Draft and remains editable only until the replacement deadline; reopening does not reactivate or rewrite those historical records. Original Submitted contributions remain immutable. Reopening supersedes any current generation and revokes active Questionnaire and Answer Key releases; new output and releases require separate actions after correction.",
                    "For historical Manual Review with Structured Case/Scenario Exam Lifecycle off, after contribution is Closed use the legacy Stage 6 Blueprint for No Sections or exact ordered section quotas. The assigned reviewer uses Confidential Review for question placements and reviewer-owned textual atomic scenarios only. Legacy Stage 6 lists, edits, deletes, member replacement, and readiness exclude faculty-owned Cases; Phase 2A does not feed those Cases into generation. Aggregate readiness applies fixed campus and 30/50/20 difficulty Hamilton margins plus exact section margins without persisting selected questions.",
                    "When aggregate readiness is READY, the assigned reviewer opens Generate Sets. Generate persists Set A and Set B atomically; Regenerate requires a reason and preserves the superseded revision. The busy indicator is indeterminate and browser-side only, while server locks, idempotency, and stale-input checks remain authoritative.",
                    "For Automatic Generation, use Release Exam for Printing to choose the exact generated revision and bounded Asia/Manila Print From/Until window. Releasing a replacement revokes but preserves the prior release record; regeneration never makes the newer revision printable automatically.",
                    "Open Equivalent course codes to save an explicit tenant group of at least two operational Course records. Enter its label, add each exact code through search, choose the primary, and Save; edits and retirement refresh in place. Saved versions are captured for future Automatic cycles and applied when member settings and full-campus authority permit; an authorized manager can use Apply saved group after another editor finishes the settings. A blocked cycle plan shows its reason and an authorized correction or audited reasoned exception path; exception authority includes every frozen member-offering campus even when an offering is now inactive. Historical Midterm groups are read-only references and require a fresh signed review before explicit adoption; changed primary or membership details require review again. Matching unused secondary blueprints may be retained as historical after a protected review; safe separation restores their original structure with an audit record, while unsafe separation is blocked. Partial campus authority or a direct DENY hides group details. Reopen for correction does not repair a wrong member mapping. For an existing Open Automatic cycle with no saved-definition plan, select the cycle on Equivalent course codes and choose Review application to this cycle for an active saved group. Check the resolved CycleCourse IDs and codes, primary, frozen campuses, classification, configuration, blueprint ownership and ordered sections before Pin plan and apply group. The confirmation is short-lived and rejects changed or unsafe facts without a partial plan or group. A matching secondary blueprint is retained with its sections as historical; a primary-only blueprint remains with the primary. Opened faculty intake, frozen structure, downstream generation or release, or incomplete campus authority blocks application. New definitions never silently apply to old cycles.",
                ],
                "check_first": [
                    "Confirm the selected tenant and every participating campus in the grouped unit; assigning an Exam Department does not grant access or assign its Area Chair.",
                    "Review application to this cycle appears only when your generation permission covers every frozen member-offering campus, even if an offering is now inactive. A direct campus DENY hides the action.",
                    "After a saved-group action refreshes the list, continue from the action shown on the refreshed card.",
                    "Before choosing Exempt, confirm the course has no faculty contribution or question work. That downstream activity blocks Exempt only; a saved exam configuration is preserved and becomes dormant while Exempt.",
                    "For Manual Review, confirm the explicitly assigned reviewer still has an active exact-department role and review/generate permission. Automatic Generation does not require or use that reviewer assignment.",
                ],
                "actions": [
                    {
                        "name": "Exempt",
                        "does": "Changes an Included course to Exempt and records the category, reason, actor, time, reviewer, and scope in the audit trail.",
                        "when": "Use it for an approved course that should not enter the departmental written-exam workflow.",
                        "avoid": "Do not use it after faculty contribution or question work has begun.",
                        "result": "Any saved exam configuration is preserved but dormant. The assigned reviewer may still see the course as read-only, but no later exam action is permitted.",
                        "editable": "The course may be restored while the cycle remains Draft. No downstream data is deleted.",
                    },
                    {
                        "name": "Restore to Included",
                        "does": "Reverses an exemption while preserving the original course, offering, responsible-department snapshots, and saved exam configuration.",
                        "when": "Use it when the course must participate again before later exam work starts.",
                        "avoid": "Do not treat Restore as a way to bypass an inactive department. Faculty contribution or question activity is an Exempt-only blocker, not a Restore blocker.",
                        "result": "An eligible reviewer is retained; an ineligible reviewer is cleared and must be reassigned.",
                        "editable": "Restore is allowed while the cycle remains Draft. No downstream data is deleted, and the Included course can proceed to later stages only after their separate controls are implemented.",
                    },
                    {
                        "name": "Release Exam for Printing",
                        "does": "Revalidates automatic generation-management authority across every participating campus, then releases one exact complete Set A/Set B revision for a bounded faculty window.",
                        "when": "Use it after confirming the intended immutable revision and print schedule. Release a regenerated revision explicitly when it should replace the prior printable version.",
                        "avoid": "Do not assume the current or newest generation is printable, and do not copy confidential question content into release notes or audits.",
                        "result": "Currently assigned faculty can print sanitized Set A and Set B only inside the active window; release and access events are audited without question content or answers.",
                        "editable": "The active release may be revoked or replaced. Historical release rows remain auditable and are never rewritten to another revision.",
                    },
                ],
                "avoid": "Do not confuse Included with a separate action. New cycle courses start Included; Restore is the only reverse of Exempt.",
                "next_step": "Review the generated immutable Set A and Set B revision, then create the exact faculty print release when scheduled. PDF, Pair Code, and QR outputs remain later gated stages.",
            },
            {
                "code": "departmental-exam-planning-readiness",
                "title": "Exam Readiness",
                "audience": "Authorized academic supervisors and exam-planning staff",
                "permissions": ["departmental_exams.view_planning_readiness"],
                "purpose": "Provides a read-only, authorization-filtered view of live active/open offerings, enrollment, teaching-assignment acceptance, Faculty-role readiness, and TMP account activation.",
                "menu_path": "Admin Portal -> Departmental Exam Builder -> Exam Readiness",
                "steps": [
                    "Select an authorized Academic Year and Term, then optionally narrow by Exam Department, campus, assignment status, Faculty Active, or TMP Account Status.",
                    "Review Exam Department, course, and overall totals. Exam Department grouping comes only from Course.exam_department; unassigned courses appear only with global department scope for their exact campus.",
                    "Use the faculty/section rows to identify accepted assignments, inactive Faculty-role scope, accounts that are not activated, and active/open offerings with no active faculty assignment.",
                    "Open Print / Printer-Friendly View only when both view_planning_readiness and print_planning_readiness are assigned for a shared exact scope.",
                ],
                "check_first": [
                    "Confirm the current active tenant and the campuses and Exam Departments you are authorized to review.",
                    "Remember that Faculty Active, TMP Account Status, and assignment acceptance are separate indicators.",
                ],
                "actions": [
                    {
                        "name": "Apply Filters",
                        "does": "Narrows rows and every subtotal/overall total within the already authorized offering base.",
                        "when": "Use it to focus onboarding, enrollment, and answer-sheet planning follow-up.",
                        "avoid": "Do not interpret an unavailable filter choice as evidence that another campus or department has matching records.",
                        "result": "Only authorized matching offerings, rows, and totals remain visible.",
                        "editable": "The report is read-only and changes no academic, assignment, user, or examination record.",
                    },
                    {
                        "name": "Print / Printer-Friendly View",
                        "does": "Renders the same filtered report with a clean institutional heading and print-safe grouped tables.",
                        "when": "Use it only for an authorized operational copy.",
                        "avoid": "Print permission alone does not provide report access; both permissions must overlap in the requested scope.",
                        "result": "The printed totals and rows remain restricted to the shared authorized scope.",
                        "editable": "Printing is read-only and does not create an export record or alter report data.",
                    },
                ],
                "avoid": "Do not use faculty home department, ordinary course department, or offering department as the report's Exam Department grouping.",
                "next_step": "Follow up on unassigned offerings, pending acceptance, inactive Faculty roles, or unactivated accounts through their existing authorized workflows.",
            },
            {
                "code": "departmental-exam-confidential-output",
                "title": "Questionnaire Output, Answer Keys, and Generation Audits",
                "audience": "Authorized Automatic-generation managers, Admin printers, and generation auditors",
                "permissions": [
                    "departmental_exams.view_generated_exams",
                    "departmental_exams.print_generated_exams",
                    "departmental_exams.manage_exam_generation",
                    "departmental_exams.audit_generated_exams",
                    "departmental_exams.release_answer_keys",
                ],
                "purpose": "Operates exact-revision Faculty releases and Admin-only confidential output, then reviews deterministic selection and integrity evidence without exposing raw fingerprints.",
                "menu_path": "Admin Portal -> Departmental Exam Builder -> Exam Generation Status or Release Exam for Printing",
                "steps": [
                    "In Questionnaire Releases, choose one authorized participating campus or All Campuses, then select primary-owned current Generated examinations. All Campuses expands only to active campuses participating through included unit members. Review every exact primary/campus/revision, current release state, and the shared Faculty print window before confirming. Each campus keeps its own window and history; revoke one campus explicitly. Generation-management authority remains required for the complete examination unit. A later-added campus is not released automatically.",
                    "In Answer Key Releases, the existing single-campus path remains available. All Campuses expands each selected recipient course only to its active participating campuses; it never selects other recipients. Review every primary/recipient/campus/revision and current release state with one common window and the required all-sessions-concluded attestation. The complete-unit release-answer-keys permission, direct DENY, superuser handling, and Manual Review gates remain authoritative. Revocation stays per campus.",
                    "On Release Exam for Printing, confirm the exact course and revision before setting Print From and Print Until. Faculty print buttons appear only for that released revision while the common Asia/Manila window is active; regeneration requires a separate release for the newer revision.",
                    "For several courses, Bulk Print Release lists only each examination unit's current Generated revision. Choose one campus or All Campuses, select rows individually or use Select All Visible, confirm the selected count and displayed-record badge, and review every expanded target with one common window. The batch remains all-or-nothing, while each campus keeps an independent exact-revision release record and history.",
                    "Use Print Set A or Print Set B for Admin-only printing when Faculty release is unnecessary. Choose Letter (default), A4, or Legal before opening the browser print dialog. The heading follows the confirmed Standardized or Departmental course examination classification; an unconfirmed legacy classification uses the neutral EXAMINATIONS heading. Supported scientific notation in Question Text and Choices A-D renders from escaped immutable snapshots before printing. Admin Direct Print does not create, replace, or extend a Faculty release.",
                    "Open the confidential Set A or Set B Answer Key only for the intended exact revision. Answer keys are restricted to authorized users and are never provided to Faculty through questionnaire printing.",
                    "For a separate Faculty Answer Key release, choose Target Campus and load recipient courses. Review the recipient course and primary-owned exact current-final revision, set Available From and Available Until, and confirm that all examination sessions for the course have concluded. A superseded revision is immediately blocked and a newer revision requires its own explicit release.",
                    "Use the Release Center tabs to keep Questionnaire Releases and Answer Key Releases separate. Both tabs keep selected exact targets while course code/name, Department, and Release Status filters change what is visible. The selected total and hidden-selected count show the complete batch; use Show selected or Clear selection as needed. Select All Visible changes only visible, eligible rows. Changing the cycle clears affected selections. In Bulk Answer Key Release, first select an explicit Target Campus and load its recipient courses; changing campus clears only Answer Key selections. Use View details to review one authorized primary-course, recipient-course, and campus target without changing selections or filters, including on Past / Closed cycles. Details show the exact current-final revision, availability/status, required session attestation, release or revoke controls, target history, and authorized Who Viewed links. Browse scoped Answer Key history by authorized campus, including inactive campuses marked history only; they cannot receive new releases and are never shown as Faculty-available. Before revoking from the summary, details, or scoped history, confirm the displayed campus, recipient course, and exact release revision. A successful revoke refreshes the current release view; if the revoke succeeds but refresh fails, use Retry refresh without submitting another revoke. Detail navigation, review confirmation, and a revoke keep the selected cycle and tab; Answer Key navigation also keeps the target campus. An unsuccessful ordinary individual release returns the target details with the entered window and validation errors. Historical and bulk-ineligible scoped targets remain in the history index.",
                    "If Answer Key batch review finds an invalid selection or window, use Back to Release Center to correct it. Back retains your selected campus only while that campus remains authorized for Answer Key release; the cycle and Answer Key tab remain selected.",
                    "For either bulk release, review every selected target, including hidden selections, before confirming the shared window. Questionnaire rows have a View details action for exact revisions, Admin Print Set A/B, Automatic Audit, release controls, and history; loading details never runs an audit. For Answer Keys, each target keeps its campus, recipient course, primary-owned exact revision, and required all-sessions-concluded confirmation. Equivalent member courses require their own selection. The final release revalidates every row, and stale, incomplete, unauthorized, or superseded rows roll back the complete batch.",
                    "Legacy unscoped releases retain their original history but no longer grant Faculty access; explicitly reissue each intended campus/course after reviewing the current final revision and attestation. Use Who Viewed for an exact campus/course Answer Key release to review Faculty users who successfully opened the actual authorized Set A or Set B page, with first/last timestamps. Menu visibility, denied requests, Answer Key printing, and Checking Master printing do not count as Viewed.",
                    "In Question Selection Audit, summary counts mean: Submitted Questions is the persisted eligible source-row total; Unique Logical is the number of logical questions after equivalence grouping; Duplicate/Equivalent Copies is Submitted minus Unique Logical; Set A and Set B are their persisted item totals; Overlap is the number of logical questions selected in both sets; Selected Unique is the union selected by either set; Not Selected is the authoritative logical source pool outside that union.",
                    "Audit columns are No. (displayed report line), Question, Contributor, Campus / Context, Difficulty, Correct Answer, Source (Q### r#), Set A position, Set B position, and Equivalence Status.",
                    "Equivalence Status is Unique, Selected representative (EQ-###), Equivalent copy not selected (EQ-###), or Unselected equivalent group (EQ-###). EQ-### is an audit-friendly group label, never a raw hash.",
                    "For a fast review, use Summary -> Selected in Both -> Duplicate/Equivalent -> Not Selected.",
                    "Automatic Generation Audit reports PASS when every available deterministic integrity check passes, WARNING when an unavailable legacy source snapshot prevents a complete check without proving failure, and FAIL when a deterministic check detects a mismatch. This is not AI judgment; newly generated revisions retain full source-audit evidence, while older revisions may legitimately show unavailable-check warnings.",
                ],
                "check_first": [
                    "Confirm the tenant, course, exact revision number, and intended Set A or Set B.",
                    "Confirm the Faculty release window and selected count before submitting a single or bulk release.",
                    "Treat answer keys, correct answers, contributor details, and audit reports as confidential output.",
                ],
                "actions": [
                    {
                        "name": "Release Exact Revision",
                        "does": "Creates or replaces one primary-course and campus Faculty print release for the selected immutable revision and Print From/Until window.",
                        "when": "Use it when Faculty should print that exact revision during a bounded window.",
                        "avoid": "Do not assume regeneration transfers the release to a newer revision.",
                        "result": "Faculty Set A and Set B buttons are available only during the active window and only under current assignment authorization.",
                        "editable": "A later release replaces the active row while preserving the earlier row as revoked history.",
                    },
                    {
                        "name": "Bulk Print Release",
                        "does": "Applies one common window to selected primary-owned current Generated revisions in one all-or-nothing submission.",
                        "when": "Use it after verifying the displayed-record badge and selected count; Select All includes only selectable rows.",
                        "avoid": "Do not mix unauthorized, cross-tenant, incomplete, or multiple same-course revisions in one batch.",
                        "result": "Each expanded campus target receives its own independently governed revision-bound release record.",
                        "editable": "Each resulting release may later be replaced or individually revoked through the existing controls.",
                    },
                    {
                        "name": "Admin Direct Print",
                        "does": "Opens sanitized Print Set A or Print Set B output for an exact revision without a Faculty release, with Letter (default), A4, and Legal paper choices.",
                        "when": "Use it for authorized Admin-only printing cases.",
                        "avoid": "Do not treat direct printing as permission for Faculty access.",
                        "result": "A private, no-store questionnaire is rendered without answers or internal audit metadata; supported scientific notation finishes rendering before the print dialog opens. Generated preview and print remove leading and trailing blank MCQ spacers and retain at most one internal blank line, while keeping meaningful formatting, spaces between formatted words, tables, mathematical notation and Case narratives. Existing revisions receive this display correction without regeneration.",
                        "editable": "Printing is read-only and does not change Faculty release state.",
                    },
                    {
                        "name": "Faculty Answer Key Release",
                        "does": "Releases exact Set A/B correct-answer snapshots under a separate bounded window after the all-sessions-concluded confirmation.",
                        "when": "Use it only after all examination sessions for the grouped course have concluded.",
                        "avoid": "Do not reuse the Questionnaire window or assume a regenerated revision inherits access.",
                        "result": "Currently assigned Faculty receive separate View and Print actions for both sets only inside the active window.",
                        "editable": "The active release may be revoked or replaced; every prior row remains immutable history.",
                    },
                    {
                        "name": "Bulk Answer Key Release",
                        "does": "Applies one common Answer Key availability window to selected recipient courses at one explicit campus or All Campuses where each selected recipient participates, using the primary-owned current Generated revision for Automatic processing or current Locked revision for Manual Review in one all-or-nothing submission.",
                        "when": "Filter the authorized list, review the visible eligible count, use Select All Visible or individual choices, and proceed only after all examination sessions for every selected course have concluded.",
                        "avoid": "Do not select an obsolete displayed pair or treat a historically active release on a superseded revision as Faculty-accessible.",
                        "result": "Each selected course retains its own exact release record; identical retries are safe no-ops, while real changes preserve replacement history.",
                        "editable": "Each active release remains separately revocable, and Who Viewed remains bound to the exact historical release.",
                    },
                    {
                        "name": "Answer Key / Selection Audit",
                        "does": "Shows confidential exact-revision Set A/B answers and authoritative selection/equivalence evidence.",
                        "when": "Use it for authorized academic review of the persisted revision.",
                        "avoid": "Do not give these reports to Faculty or interpret EQ-### as a raw fingerprint.",
                        "result": "The requested historical or current revision is shown without silent substitution.",
                        "editable": "Reports are read-only and access-audited.",
                    },
                    {
                        "name": "Run Automatic Audit",
                        "does": "Runs deterministic revision-bound source, digest, membership, quota, overlap, and integrity checks.",
                        "when": "Use it when an authorized audit result is required for that exact revision.",
                        "avoid": "Do not interpret a legacy unavailable-check WARNING as a proven failure or as AI judgment.",
                        "result": "An immutable PASS, WARNING, or FAIL audit run is retained for the revision.",
                        "editable": "Prior audit runs remain immutable; a later run creates separate history.",
                    },
                ],
                "avoid": "Never disclose questionnaires, answer keys, correct answers, contributor identities, or audit evidence outside authorized operations.",
                "next_step": "Confirm the exact revision and window, complete the required print or audit task, and retain confidential output only through approved handling procedures.",
            },
        ],
    },
    {
        "code": "grading-setup",
        "title": "Grading Setup",
        "summary": "Define how activities become component, period, and final grades.",
        "topics": [
            {
                "code": "grading-template",
                "title": "Grade Formula Setup",
                "audience": "Authorized grading administrators and template reviewers",
                "permissions": [
                    "grading_templates.read",
                    "template_periods.read",
                    "template_components.read",
                    "template_subcomponents.read",
                    "template_details.read",
                ],
                "purpose": "Defines grading periods, major components, subcomponents, activity types, score-entry rules, and weights.",
                "menu_path": "Admin Portal -> Grading -> Grading Templates",
                "steps": [
                    "Open Grading -> Grading Templates from the left navigation.",
                    "To create a new setup, click Add Template. To review an existing setup, find the template row.",
                    "Click the Builder icon on the template row.",
                    "Inside Builder, click Add Period, then add or edit the major Components for that period.",
                    "Under each major component, add or edit Subcomponents such as Quizzes or Participation/Output.",
                    "Under Participation/Output, add the allowed Detail Items and set Detail Computation to Average Activities when required by policy.",
                    "Confirm that the major component weights total 100% for the period and that each lower level has a valid positive setup.",
                    "Return to Grading Templates and click Test Calculator to verify sample results.",
                    "When the draft is complete, use Submit for Approval, Review Approval, and Publish according to the configured governance route.",
                ],
                "check_first": [
                    "Confirm the template is for the correct program or course group.",
                    "Check that every required weight total is 100%.",
                    "Check whether each subcomponent uses Weighted Details or Average Activities.",
                    "Test the formula before approval or publication.",
                ],
                "actions": [
                    {
                        "name": "Builder",
                        "does": "Opens the complete template structure.",
                        "when": "Use it to review periods, components, subcomponents, and details together.",
                        "avoid": "Do not change a live template without checking affected classes.",
                        "result": "Saved changes affect classes that resolve to that template according to governance rules.",
                        "editable": "Draft records are editable; approved or published records may require formal change control.",
                    },
                    {
                        "name": "Testing Calculator",
                        "does": "Shows sample results without saving student grades.",
                        "when": "Use it before approval, publication, or assignment.",
                        "avoid": "Do not treat calculator samples as official grades.",
                        "result": "A preview explains the formula path and computed sample.",
                        "editable": "No grade records are changed.",
                    },
                    {
                        "name": "Submit for Approval / Approve / Publish",
                        "does": "Moves the template through governance and makes an approved setup available.",
                        "when": "Use each action only after the previous review stage is complete.",
                        "avoid": "Do not publish a template with incomplete weights or missing periods.",
                        "result": "The template status and approval history are updated.",
                        "editable": "Published changes may require a hotfix or a new template version.",
                    },
                ],
                "avoid": "Do not change a published template used by live classes without an approved impact review. TeacherMate+ uses Raw Score Base-50 for faculty score encoding.",
                "next_step": "Assign the published template to the correct courses and term.",
            },
            {
                "code": "template-hotfix",
                "title": "Change a Published Template Using a Hotfix",
                "audience": "Authorized template hotfix requesters, reviewers, and final approvers",
                "permissions": [
                    "template_hotfixes.read",
                    "template_hotfixes.create",
                    "template_hotfixes.review",
                ],
                "purpose": "Provides a governed route for an urgent change to a published grading template already used by classes.",
                "menu_path": (
                    "Admin Portal -> Grading -> Grading Templates -> Hotfix, then "
                    "Admin Portal -> Grading -> Template Hotfix Requests"
                ),
                "steps": [
                    "Before changing the template, export or record the current grade summaries and identify which gradebooks are Draft, Submitted, Reopened, or Locked.",
                    "Open Grading -> Grading Templates and find the published template.",
                    "Click the Hotfix icon on that template row.",
                    "Choose the apply mode: Future Only, Active Not Submitted, Selected Offerings, or Requesting Faculty's Accepted Offerings.",
                    "For Selected Offerings, select only the affected active classes.",
                    "Enter a clear academic justification that describes the requested structure, weight, or computation change and its intended effective date.",
                    "Click Create Hotfix Request.",
                    "An authorized reviewer opens Grading -> Template Hotfix Requests, opens the request, and checks the impact preview and affected classes.",
                    "Complete every configured review step. At the final apply step, enter the required decision reason and type APPLY HOTFIX.",
                    "Review the Applied result, affected offering count, recomputed offering count, and any skipped classes.",
                ],
                "check_first": [
                    "Confirm that the template is published and that you selected the correct tenant.",
                    "Identify every course and class currently resolving to the shared template.",
                    "Confirm whether any affected grading period has already been submitted or locked.",
                    "Check that revised component weights and subcomponent settings remain valid.",
                    "Decide whether the change is for future classes, all active unsubmitted classes, or selected offerings only.",
                ],
                "actions": [
                    {
                        "name": "Hotfix",
                        "does": "Opens the request form for the selected published grading template.",
                        "when": "Use it for an approved urgent correction that cannot wait for a future template version.",
                        "avoid": "Do not use it merely to experiment with a live formula.",
                        "result": "A pending governed hotfix request is created; no grade changes occur yet.",
                        "editable": "The request is reviewed before final application.",
                    },
                    {
                        "name": "Apply Mode",
                        "does": "Controls which offerings are selected for immediate recomputation after final approval.",
                        "when": "Choose the narrowest scope that satisfies the approved academic policy.",
                        "avoid": "Do not choose a broad mode without reviewing every affected class.",
                        "result": "The impact preview identifies the target offerings.",
                        "editable": "The selected mode belongs to the submitted request and should be checked before approval.",
                    },
                    {
                        "name": "Approve & Apply",
                        "does": "Records the final approval and runs the approved recomputation for eligible target offerings.",
                        "when": "Use it only after checking the impact preview, weights, submission states, and justification.",
                        "avoid": "Do not apply when the request would improperly alter submitted grades.",
                        "result": "Eligible unsubmitted offerings are recomputed; submitted offerings in restricted modes are skipped and reported.",
                        "editable": "Submitted official grades still require the Correction of Grades workflow.",
                    },
                ],
                "avoid": (
                    "Do not assume Selected Offerings creates separate template structures. The template remains shared; "
                    "the selected scope controls immediate recomputation. Never use a hotfix to silently replace official submitted grades."
                ),
                "next_step": (
                    "Verify an affected faculty gradebook and its Explain This Grade result. Use Correction of Grades for any approved change to an already submitted official grade."
                ),
                "workflow": {
                    "starts": "An authorized admin, CAO, or other configured requester creates the hotfix request.",
                    "reviews": "The configured hotfix reviewer checks the academic reason, scope, and impact preview.",
                    "approves": "The configured final hotfix approver applies the request using the required confirmation.",
                    "receives": "Affected faculty and academic operations receive the implemented policy instructions through institutional communication.",
                    "complete": "The request is Applied or Rejected, eligible offerings are processed, and skipped offerings are documented.",
                    "records": "Request scope, justification, workflow decisions, reviewers, timestamps, affected offerings, recomputation results, skipped classes, and audit logs.",
                },
            },
            {
                "code": "grading-assignment",
                "title": "Assign the Grade Setup and Verify Coverage",
                "audience": "Campus administrators and authorized grading administrators",
                "permissions": [
                    "course_template_assignments.read",
                    "course_base_overrides.read",
                    "tenant_grading_profiles.read",
                ],
                "purpose": "Connects an approved grade formula to the classes that faculty will use.",
                "menu_path": (
                    "Admin Portal -> Grading -> Course Template Assignments; "
                    "Admin Portal -> Grading -> Tenant Grading Profiles"
                ),
                "steps": [
                    "Open Grading -> Course Template Assignments.",
                    "Click Bulk Assign Template.",
                    "Choose the published grading template and the intended courses.",
                    "For the normal regular template, leave Effective term blank. This makes it the default template for the course.",
                    "For a Summer-only template, choose the exact Summer term. That Summer row overrides the default only during that Summer term.",
                    "Save the assignment and use the missing-template filters to confirm coverage.",
                    "After Summer, the course automatically uses the blank/default regular template again. Do not reassign the regular template unless a later term needs a different rule.",
                    "If institution-wide formula or final-grade behavior is needed, open Grading -> Tenant Grading Profiles and review the matching profile.",
                    "Open a sample faculty class and confirm that it resolves to the intended template.",
                ],
                "check_first": [
                    "Confirm the template is approved and published.",
                    "Confirm the course, term, and campus coverage.",
                    "Review the missing-template coverage indicators.",
                    "Check whether any class has a special Base-50 override.",
                ],
                "actions": [
                    {
                        "name": "Assign Grade Setup",
                        "does": "Links a published template to one or more courses.",
                        "when": "Use it before faculty begins creating activities.",
                        "avoid": "Do not create conflicting assignments for the same scope.",
                        "result": "Affected classes resolve to the selected grading template.",
                        "editable": "Changes after encoding starts require careful impact review.",
                    },
                    {
                        "name": "Regular and Summer Templates",
                        "does": "Keeps the regular template as the blank/default assignment and uses a separate exact-term row for Summer.",
                        "when": "Use it when the same course is offered in regular terms and Summer with different grading periods.",
                        "avoid": "Do not edit the regular four-period template just to make it fit Summer.",
                        "result": "Summer classes use the Summer template; later regular classes return to the regular default template.",
                        "editable": "Create these rows before faculty creates activities, scores, submissions, or locks.",
                    },
                    {
                        "name": "Base-Value Exception",
                        "does": "Overrides the normal score-conversion base for a specific class.",
                        "when": "Use it only for an approved academic exception.",
                        "avoid": "Do not use it to correct individual student scores.",
                        "result": "Future recomputation uses the approved class base value.",
                        "editable": "Yes, but live-grade changes must be reviewed and audited.",
                    },
                ],
                "avoid": "Do not open encoding while any active class lacks a valid grade setup.",
                "next_step": "Set the active grading period and deadline controls, then verify a sample faculty class.",
            },
        ],
    },
    {
        "code": "submission-governance",
        "title": "Submission, Reopening, and Corrections",
        "summary": "Monitor completion and use the correct route when grades need more work.",
        "topics": [
            {
                "code": "submission-monitor",
                "title": "Gradebook Submission Monitor",
                "audience": "Campus administrators and authorized academic reviewers",
                "permissions": ["grade_submissions.read", "grading_periods.read"],
                "purpose": "Shows whether each period gradebook is Draft, Submitted, or Reopened.",
                "menu_path": (
                    "Admin Portal -> Grading -> Submissions; "
                    "Admin Portal -> Grading -> Period Locks"
                ),
                "steps": [
                    "Open Grading -> Submissions.",
                    "Set the campus, academic year, term, and grading period filters.",
                    "Find the course and section, then open its gradebook review.",
                    "For deadline or access questions, open Grading -> Period Locks and check the applicable rule.",
                    "Use the overdue report for gradebooks that remain unsubmitted after the deadline.",
                ],
                "check_first": [
                    "Confirm the campus, term, and grading period.",
                    "Check the accepted faculty assignment and deadline.",
                    "Open the gradebook before deciding that a displayed result is wrong.",
                ],
                "actions": [
                    {
                        "name": "View Gradebook",
                        "does": "Opens a read-only faculty gradebook for review.",
                        "when": "Use it to inspect readiness, scores, and computed summaries.",
                        "avoid": "Do not interpret Draft as approved or posted; those are not ordinary submission statuses.",
                        "result": "The current gradebook is displayed and the access is auditable.",
                        "editable": "The reviewer does not edit faculty scores from this view.",
                    },
                    {
                        "name": "Overdue Report",
                        "does": "Lists accepted classes that remain unsubmitted after the deadline.",
                        "when": "Use it for daily compliance follow-up.",
                        "avoid": "Do not include pending or declined faculty assignments as gradebook non-compliance.",
                        "result": "The report identifies the course, section, period, faculty, and missing readiness records.",
                        "editable": "The report itself changes nothing.",
                    },
                ],
                "avoid": "Do not describe a Submitted gradebook as formally approved or posted unless a future workflow adds those statuses.",
                "next_step": "Follow up an overdue draft, review a reopen request, or use correction governance for submitted grades.",
            },
            {
                "code": "reopen",
                "title": "Gradebook Reopen Requests",
                "audience": "Reviewers explicitly assigned by the Superadmin for the affected scope",
                "permissions": ["reopen_requests.read", "reopen_requests.review"],
                "purpose": "Temporarily restores encoding or submission access to an eligible locked or overdue gradebook.",
                "menu_path": "Admin Portal -> Grading -> Reopen Requests",
                "steps": [
                    "Open Grading -> Reopen Requests.",
                    "Filter the queue to the affected campus and current request status.",
                    "Open the request and verify the course, section, faculty member, period, deadline, and justification.",
                    "Choose Approve or Reject and enter clear review remarks.",
                    "After approval, monitor the class until the faculty member resubmits within the allowed window.",
                ],
                "check_first": [
                    "Confirm the request belongs to your assigned tenant and campus.",
                    "Read the faculty justification and verify the deadline and submission status.",
                    "Confirm that reopening, rather than correction, is the correct route.",
                ],
                "actions": [
                    {
                        "name": "Approve",
                        "does": "Creates a limited reopen window for the requested gradebook.",
                        "when": "Use it when the request is valid and further encoding or submission is justified.",
                        "avoid": "Do not approve a submitted post-deadline grade change that belongs in Correction of Grades.",
                        "result": "The request and gradebook status are updated and faculty can work during the allowed window.",
                        "editable": "Faculty may edit until resubmission or expiry.",
                    },
                    {
                        "name": "Reject",
                        "does": "Closes the request without reopening the gradebook.",
                        "when": "Use it when the reason is insufficient or the wrong workflow was used.",
                        "avoid": "Do not reject without clear review remarks.",
                        "result": "The decision and remarks are recorded.",
                        "editable": "A new request may be filed when justified.",
                    },
                ],
                "avoid": "Do not approve requests outside your assigned campus scope.",
                "next_step": "Monitor the gradebook until faculty resubmits it.",
                "workflow": {
                    "starts": "Faculty files the request.",
                    "reviews": "An explicitly assigned scoped reviewer checks it.",
                    "approves": "The same authorized reviewer approves or rejects it.",
                    "receives": "Faculty receives the decision and, if approved, temporary access.",
                    "complete": "The gradebook is resubmitted or the reopen window expires.",
                    "records": "Request status, reviewer, remarks, timestamps, submission status, and audit logs.",
                },
            },
            {
                "code": "corrections",
                "title": "Correction of Grades",
                "audience": "Faculty, assigned reviewers, academic approvers, and registrar staff",
                "permissions": ["corrections.read", "corrections.review", "corrections.create_on_behalf"],
                "purpose": "Handles audited changes to grades that have already been submitted.",
                "menu_path": (
                    "Admin Portal -> Grading -> Correction Queue; "
                    "Admin Portal -> Grading -> Create Correction On Behalf"
                ),
                "steps": [
                    "Open Grading -> Correction Queue to review an existing request. Register your own e-signature in My Signature before approval; rejection does not require a signature. A retry records only the original approval step, and captured signatures survive later credential changes.",
                    "Open the request and compare the From value, To value, student, grading item, reason, and attachment.",
                    "Record the current approval-step decision with clear remarks.",
                    "Use Email history on the review page to inspect individual recipient attempts; Sent means accepted by the email backend.",
                    "Authorized configuration administrators can expand the Grade Correction Email Reminders card in Configuration Management, set its toggle, frequency and time, then choose Save reminder settings (default on, every calendar day at 08:00 Asia/Manila). Viewing a request does not stop reminders.",
                    "If authorized staff must start the request, open Grading -> Create Correction On Behalf and register your own e-signature in My Signature. You sign as administrative petitioner; the faculty concerned is identified separately. Return to the form after setup and retry with its retained submission identity.",
                    "Complete the configured approval route and verify the recomputed official result after final approval.",
                ],
                "check_first": [
                    "Confirm the gradebook was submitted.",
                    "Check the From value, To value, student, activity, and reason.",
                    "Review supporting attachments and the configured approval route.",
                ],
                "actions": [
                    {
                        "name": "Create on Behalf",
                        "does": "Starts a correction request for a faculty member when authorized.",
                        "when": "Use it only with a documented institutional reason.",
                        "avoid": "Do not bypass the configured reviewers.",
                        "result": "A pending correction request and audit record are created.",
                        "editable": "It follows the same approval rules as a faculty request.",
                    },
                    {
                        "name": "Approve / Reject",
                        "does": "Records the review decision at the current approval step.",
                        "when": "Approve only when the evidence and corrected values are complete.",
                        "avoid": "Do not approve from the list page without opening the request.",
                        "result": "Final approval applies eligible score changes, recomputes grades, and preserves the audit trail.",
                        "editable": "Further changes require another correction request.",
                    },
                    {
                        "name": "Official Report",
                        "does": "Generates or opens the correction document when enabled.",
                        "when": "Use it after the required approval stage.",
                        "avoid": "Do not print an unapproved request as an official correction.",
                        "result": "A traceable registrar reference is produced.",
                        "editable": "The report reflects the stored correction record.",
                    },
                ],
                "avoid": "Never edit database values or ask faculty to overwrite submitted grades outside the correction workflow.",
                "next_step": "Complete the configured approval route and provide the official result to the registrar.",
                "workflow": {
                    "starts": "Faculty or an authorized admin creates the request.",
                    "reviews": "The configured academic reviewer checks the evidence and values.",
                    "approves": "The final configured approver makes the final decision.",
                    "receives": "Faculty and configured registrar recipients receive the result.",
                    "complete": "The approved change is applied or the request is rejected/closed.",
                    "records": "Original and corrected values, reasons, attachments, approval steps, recomputed grades, and audit logs.",
                },
            },
        ],
    },
    {
        "code": "reports-monitoring",
        "title": "Reports and Monitoring",
        "summary": "Use reports for checking and official follow-through, not as substitutes for source records.",
        "topics": [
            {
                "code": "reports",
                "title": "Operational and Official Reports",
                "audience": "Authorized campus, academic, and registrar staff",
                "permissions": [
                    "grading_analytics.read",
                    "grade_distribution_monitor.read",
                    "faculty_analytics.read",
                    "faculty_final_clearance.read",
                    "audit_logs.read",
                ],
                "purpose": "Supports academic review, submission follow-up, clearance, audit, and printing.",
                "menu_path": (
                    "Admin Portal -> Grading -> Academic Performance Insights -> Periodical Exam Performance; "
                    "Admin Portal -> Grading -> Grading Analytics or Grade Distribution Monitor; "
                    "Admin Portal -> Academics -> Faculty Final Clearance; Admin Portal -> Audit"
                ),
                "steps": [
                    "Open the report or monitor that answers the operational question.",
                    "Faculty Final Clearance generates a Faculty Grades Completion Report in the Faculty Portal. It supports the official Faculty Clearance Form and does not approve clearance. Verify its existing Reference No. and Verification Code in the authorized campus scope. The PDF uses a manual Name and Signature line; stored-signature options for other documents are unchanged.",
                    (
                        "For Grading Analytics and Grade Distribution Monitor, TeacherMate+ starts with the "
                        "faculty members you supervise, then includes their accepted teaching assignments. "
                        "A shared course does not need a separate copy for every campus or department."
                    ),
                    (
                        "An Area Chair sees faculty in the chair's assigned department. A College Dean sees "
                        "faculty through the Area Chairs assigned within the Dean's campuses and departments."
                    ),
                    "Set the campus, academic year, term, period, course, or status filters before reviewing results.",
                    (
                        "Grade Distribution Monitor starts empty. Select Academic Year, Term and one of Prelim, "
                        "Midterm, Pre-Final or Final, then click Apply Filters. Final Exam belongs within Final. "
                        "Faculty Department selects supervised faculty relationships, not the department owning the offering. "
                        "The Grade Range defaults to 97–100; Minimum Grade and Maximum Grade accept decimals from 0 to 100 "
                        "and both bounds are inclusive. Clear Filters restores 97–100 and the empty state. "
                        "Obsolete bookmarked course filters are rejected; clear them and reapply. All eligible saved-period "
                        "classes remain visible, including zero-qualifying classes. Missing physical periods are never invented."
                    ),
                    (
                        "The authorized filter shell appears before analytics. Only explicit Apply Filters starts a search, "
                        "with an indeterminate progress indicator. Clear performs no analytics request. Browser Back/Forward "
                        "restores filters; refresh and bookmarks require Apply again. Changing filters, including sorting, "
                        "invalidates results until Apply. Without JavaScript, Apply Filters uses a protected POST submission. "
                        "Grade Range Count (highest first) orders actual saved counts before pagination with stable class ties; "
                        "Faculty (A to Z) is available. All eligible saved-period classes remain visible. "
                        "A saved search context lasts one hour; reapply after expiry or changes to authorized scope."
                    ),
                    (
                        "This is an internal, access-controlled academic oversight tool. All Statuses selects saved finalized "
                        "and unfinalized grades; status subsets use the same authorized cohort rules. Actual counts, denominators, "
                        "percentages, averages and exact frequencies are available for small classes with 1–4 graded students "
                        "and custom ranges. A legitimate zero is shown as 0; missing grades are Unavailable. No minimum-five, "
                        "complementary suppression or separate release approval is required for this monitor. "
                        "No individual student records or masked identifiers are exported. Tenant, campus, supervised-faculty "
                        "scope, RBAC and direct DENY remain mandatory. Ordinary page actions never prepare or publish a release."
                    ),
                    (
                        "View Analytics has three independent accessible accordions: PERIOD GRADES, EXAMINATION GRADES and "
                        "CLASS STANDING GRADES. Activities follow their configured grading component type. Essential source "
                        "availability notices appear beside the affected measure. The official TMP Gradebook remains the "
                        "authority; configured activity grades include Base 50 where configured. Examination and standing "
                        "totals may exceed 100 and are never normalized. Quizzes use one calculated Gradebook Quiz average "
                        "per student, not a sum of activity frequencies. A current Quiz average is not an immutable finalized "
                        "snapshot; historical Quiz calculations without original snapshots remain unavailable."
                    ),
                    (
                        "Export Excel downloads one Grade Distribution worksheet with Period Grades, Examination Grades, "
                        "Class Standing Grades and Quizzes. It uses the selected range, graded denominator and percentage "
                        "from the same saved sources as the page and modal; unavailable numerical fields are blank and marked Unavailable. "
                        "Matching class labels add department and then program only where needed; ambiguous export is rejected "
                        "without records. Literal-text protection applies to user-authored labels. Pages have 25 rows; limits "
                        "are 500 class/period rows, 50,000 saved grades and roster associations, 2,000 students per class, "
                        "200 activities and 20,000 scores per class/period, and 50,000 aggregate rows per Excel sheet. "
                        "Narrow criteria when limits are exceeded; no records are truncated. AJAX improves interaction, "
                        "but does not remove underlying query or computation costs. Analytics are not official grade equivalents."
                    ),
                    (
                        "For Periodical Exam Performance, select Midterm or Final Exam and an examination cycle. Scroll "
                        "near the bottom to load more course tables, or use Load All with progress and Cancel loading. Each heading shows COURSE CODE | COURSE TITLE; "
                        "ranked sections appear in numeric rank order, followed by unranked sections. An exact Course "
                        "code filter includes its full authorized examination unit. Ranks include all authorized "
                        "sections in that unit, even before they are displayed. Exempt courses are omitted."
                    ),
                    (
                        "An examination row receives statistics only after the exact gradebook submission is "
                        "Submitted and every eligible student has a finalized official exam grade. "
                        "Included offerings are reported regardless of historical examination classification; "
                        "authoritatively Exempt courses are omitted. Ranking also requires compatible grading "
                        "configurations within the examination unit."
                    ),
                    (
                        "Passed counts and rates compare saved confirmed exam grades against the configured passing "
                        "threshold, using the full eligible roster only when results are complete. Identity-authorized "
                        "Top Performers ranks available confirmed saved converted exam grades per campus, including ties at rank 10. "
                        "A campus with results displays its own Top 10 without waiting for other campuses; campuses without "
                        "confirmed results are omitted. The popup shows student names and converted exam grades directly; "
                        "stored raw scores and maximum points appear only when their exam activity is unambiguous. "
                        "Cross-campus Overall requires a shared assessment identity; it is not inferred from a common scale. "
                        "Final includes verified FX/Final aliases; ambiguous Final periods remain unavailable. Midterm rank "
                        "and movement compare confirmed saved Midterm results in the same valid examination unit and "
                        "authorized offering population. No student grade is recalculated. DEPTAL reflects cycle classification."
                    ),
                    (
                        "On Grading Analytics, choose one Course code to show every authorized section or "
                        "offering for that code. The rows stay separate; the filter does not combine sections."
                    ),
                    (
                        "Use Search to find a course code, course title, section, or supervised faculty name. "
                        "Course and Search work together, and Clear returns to the normal scoped view."
                    ),
                    "Open the underlying class or record when a count or warning needs confirmation.",
                    "Generate, export, or print only after confirming that the source status is appropriate.",
                ],
                "check_first": [
                    "Confirm campus, academic year, term, period, and report date.",
                    "Confirm whether the source gradebook is Draft, Submitted, or Reopened.",
                    "Treat blank examination statistics as unavailable or incomplete data, never as zero scores.",
                    "Check that student and faculty scope is correct before export or printing.",
                ],
                "actions": [
                    {
                        "name": "Filter",
                        "does": "Narrows the report without changing records.",
                        "when": "Use it before review, export, or printing.",
                        "avoid": "Do not assume an unfiltered report represents only your intended scope.",
                        "result": "The visible rows and totals refresh.",
                        "editable": "No records are changed.",
                    },
                    {
                        "name": "Export / Print / Generate PDF",
                        "does": "Creates a file or printable view from the current records.",
                        "when": "Use it after confirming scope, status, names, and dates.",
                        "avoid": "Do not distribute a draft or reopened gradebook as final.",
                        "result": "A report or document is produced; some official documents receive reference and verification codes.",
                        "editable": "Change the source record through its proper workflow, then regenerate.",
                    },
                ],
                "avoid": "Do not use prediction, analytics flags, or monitor counts as official student grades.",
                "next_step": "Resolve any source-record issue, then regenerate the report if needed.",
            },
        ],
    },
    {
        "code": "security",
        "title": "Accounts and Access",
        "summary": "Give users only the access they need and keep account changes traceable.",
        "topics": [
            {
                "code": "users",
                "title": "Users and Login Security",
                "audience": "Authorized account administrators",
                "permissions": [
                    "users.read",
                    "users.update",
                    "user_roles.update",
                    "faculty_users.view_import",
                    "faculty_users.import",
                ],
                "purpose": "Maintains user identity, campus defaults, account state, passwords, and login lockouts.",
                "menu_path": "Admin Portal -> Security -> Users or Admin Portal -> Security -> Login Lockouts",
                "steps": [
                    "Open Security -> Users and search by username, name, or email.",
                    "Open Users w/o Assigned Roles to search and page through visible accounts with no effective role. The drawer preserves your Users filters and shows active and inactive accounts with the assignment history you are authorized to see.",
                    "Open the existing account before deciding to create a new one.",
                    "Verify identity, email, default tenant, default campus, active status, and assigned roles.",
                    "Open Manage Roles to review same-tenant assignments across campuses. Activate or deactivate only where a control is shown. Read only explains why an assignment is outside your authority or unavailable.",
                    "Accounts with an effective SUPER_ADMIN role or Django superuser status are read only for ordinary administrators. The scheduled deactivation job checks protection again when each account is due.",
                    "For many new Faculty accounts, choose Import Faculty CSV, download the official template, upload it, and review every row before confirming.",
                    "For a temporary login block, open Security -> Login Lockouts and verify the user before unlocking.",
                    "For independent account login control, use Enable Login / Disable Login beside the Users row icons and confirm the target. This requires a dedicated permission and preserves loading, grades, attendance, roles, active status, and history. Ordinary account and password edits preserve this independent login restriction and its session revocation version.",
                    "Enable Login overrides existing clearance deadlines and revokes old sessions. Existing password, OTP, RBAC and deactivation requirements still apply. Reuse the existing faculty account when they return.",
                    "Automatic Faculty Login Disabling is tenant-scoped and default OFF under Administration and Security in Configurable Features. Configure whole days, minimum 1 and default 2; each day is 24 elapsed hours after the first successful official PDF in each faculty/campus/term. Day changes affect new events only. OFF permanently cancels pending deadlines without enabling disabled logins; re-enabling never revives canceled cycles or PDFs first generated while OFF. Manual Enable/Disable Login works regardless of this policy. Preview and regeneration do not reset deadlines. Review CLEARANCE_LOGIN_EXCEPTION audit events for active/open loading in another campus or term (including the next term at this campus), or other roles.",
                ],
                "check_first": [
                    "Search for the user before creating another account.",
                    "Confirm the registered email, campus, department, and active status.",
                    "Remember that portal access comes from RBAC permissions, not the Is staff field.",
                ],
                "actions": [
                    {
                        "name": "Create / Edit User",
                        "does": "Creates or updates the user's identity record.",
                        "when": "Use it after checking for an existing username or email.",
                        "avoid": "Do not grant portal access by guessing from account flags.",
                        "result": "The account is saved; role assignment controls what the user can open.",
                        "editable": "Yes, by authorized account administrators.",
                    },
                    {
                        "name": "Import Faculty CSV",
                        "does": "Creates inactive Faculty login accounts and assigns the exact scoped Faculty role from the official CSV template.",
                        "when": "Use it for approved bulk Faculty account onboarding after checking existing usernames and email addresses.",
                        "avoid": "Do not add role, password, active, staff, permission, or email-control columns. Do not enable invitation email outside an approved production rollout.",
                        "result": "Use the flow-diagram icon beside the upload-page title to view the onboarding steps. Valid rows are created or safely skipped. Faculty can sign in only after a valid invitation is accepted.",
                        "editable": "Conflicts are not changed by the importer; reconcile them manually through the approved account workflow.",
                    },
                    {
                        "name": "Send / Resend Faculty Invitation",
                        "does": "Shows the Faculty invitation state and sends a new secure password-setup link without creating another account.",
                        "when": "Open the Faculty user from Security -> Users when an invitation was disabled, not requested, failed, expired, or needs replacement.",
                        "avoid": "Do not resend within five minutes or after the account has accepted the invitation and become login-ready.",
                        "result": "A successful send uses the Account Onboarding email design, starts a fresh 24-hour period, and invalidates the previous link. After password setup, the Faculty user returns to /faculty/ to sign in.",
                        "editable": "The action stays available on the user record for authorized administrators within scope.",
                    },
                    {
                        "name": "Unlock",
                        "does": "Clears an active temporary login lockout.",
                        "when": "Use it after verifying the user's identity and reason.",
                        "avoid": "Do not unlock repeated suspicious attempts without investigation.",
                        "result": "The user may try signing in again.",
                        "editable": "Future failed attempts can create another lockout.",
                    },
                ],
                "avoid": "Do not share temporary credentials or administrative URLs through unsecured channels.",
                "next_step": "Assign only the required scoped role and verify the user's portal access.",
            },
        ],
    },
    {
        "code": "superadmin",
        "title": "Superadmin System Control",
        "summary": "Sensitive institution-wide configuration visible only to Superadmin users.",
        "superadmin_only": True,
        "topics": [
            {
                "code": "system-control",
                "title": "Tenants, Roles, Permissions, Menus, and High-Risk Tools",
                "audience": "Superadmin only",
                "permissions": [
                    "tenants.read",
                    "roles.read",
                    "permissions.read",
                    "menus.read",
                    "actual_data_reset.run",
                    "system_settings.update",
                ],
                "purpose": "Controls institution-wide access, navigation, configuration, and emergency operational tools.",
                "menu_path": (
                    "Admin Portal -> Security, Navigation, Tools, or Organization, depending on the approved system task"
                ),
                "steps": [
                    "Confirm the exact institution-wide change and its approved scope.",
                    "Open the relevant Superadmin-only page from Security, Navigation, Tools, or Organization.",
                    "Review affected roles, permissions, tenants, campuses, and active users before saving.",
                    "After saving, test the result using a scoped non-Superadmin account and review the audit log.",
                ],
                "check_first": [
                    "Confirm the tenant and intended impact.",
                    "Review affected users, roles, campuses, and records.",
                    "Record the reason and obtain institutional authorization for critical changes.",
                ],
                "actions": [
                    {
                        "name": "Change Permissions",
                        "does": "Changes which pages and actions a role can use.",
                        "when": "Use it only after reviewing affected active users.",
                        "avoid": "Critical permission additions, copies and role reactivation require delegation authority, a reason and typed confirmation. A role state change must be authorized for every affected assignment and account. Retain inactive roles that have assignment history.",
                        "result": "Access changes take effect according to the saved role and scope.",
                        "editable": "Yes, with a new audited permission change.",
                    },
                    {
                        "name": "Configure Menus",
                        "does": "Changes which permitted navigation links are displayed.",
                        "when": "Use it after the related permission and route are ready.",
                        "avoid": "Do not mistake hiding a menu for removing server permission.",
                        "result": "The portal navigation changes for matching users.",
                        "editable": "Yes.",
                    },
                    {
                        "name": "Delete Operational Data",
                        "does": "Runs the protected Actual Data Reset process.",
                        "when": "Use it only for an approved reset with verified backups and exact scope.",
                        "avoid": "Never use it as a cleanup shortcut or without a recovery plan.",
                        "result": "Selected operational records are permanently removed and the action is audited.",
                        "editable": "No. Recovery depends on a valid backup.",
                    },
                ],
                "avoid": "Do not give Campus Admin users Superadmin guidance or system-wide controls.",
                "next_step": "Verify affected portals using test accounts and review the audit log.",
            },
        ],
    },
    {
        "code": "tools-data-control",
        "title": "Tools and Data Control",
        "summary": "High-risk tools that require extra verification before data leaves or changes the system.",
        "topics": [
            {
                "code": "secure-tenant-data-export",
                "title": "Secure Tenant Data Export",
                "audience": "Superadmin and authorized Tenant Admin users",
                "permissions": ["tenant_data_export.execute"],
                "purpose": (
                    "Creates a tenant-scoped SQLite investigation file after password confirmation and email OTP verification."
                ),
                "menu_path": "Admin Portal -> Tools -> Secure Tenant Data Export",
                "steps": [
                    "Set the correct tenant scope before opening the tool.",
                    "Choose only the tenant approved for investigation.",
                    "Confirm the confidentiality acknowledgement and enter your own current password.",
                    "Open your registered account email and enter the six-digit verification code.",
                    "Download the SQLite file and store it only in an approved secure location.",
                ],
                "check_first": [
                    "Confirm written authorization and the exact tenant to export.",
                    "Confirm your Admin account has a working registered email address.",
                    "Confirm where the file will be stored, who may access it, and when it must be deleted.",
                ],
                "actions": [
                    {
                        "name": "Verify Password and Send Code",
                        "does": "Checks your current password and sends a short-lived code to your registered email.",
                        "when": "Use it only when you are ready to complete the export.",
                        "avoid": "Do not use another user's account or email to approve the export.",
                        "result": "A one-time verification challenge is created and audited.",
                        "editable": "No tenant data is exported until the email code is verified.",
                    },
                    {
                        "name": "Verify and Download",
                        "does": "Verifies the email code and streams the tenant SQLite export once.",
                        "when": "Use it after confirming the selected tenant and code.",
                        "avoid": "Do not email the file or place it in public/shared storage.",
                        "result": "The challenge is consumed and the download is audited.",
                        "editable": "The exported file is read-only evidence; changes to it do not update TeacherMate+.",
                    },
                ],
                "avoid": "Do not use this tool for routine reports, backups, or cross-tenant browsing.",
                "next_step": "Review the exported manifest and row-count tables before using the file for investigation.",
            },
            {
                "code": "faculty-feedback",
                "title": "Faculty Feedback",
                "audience": "Superadmin, Tenant Admin, and scoped Campus Admin users",
                "permissions": ["faculty_feedback.read", "faculty_feedback.export"],
                "purpose": "Reviews Faculty Portal page ratings and optional short suggestions submitted from the floating Feedback button.",
                "menu_path": "Admin Portal -> Tools -> Faculty Feedback",
                "steps": [
                    "Open Faculty Feedback from Tools.",
                    "Check the summary counts for Happy, Neutral, Sad, and suggestions.",
                    "Filter by tenant, campus, rating, date, faculty, page feature, or suggestion status.",
                    "Open long suggestions only when needed for review.",
                    "Export CSV only when you are authorized to handle the filtered records.",
                ],
                "check_first": [
                    "Confirm your selected tenant and campus scope.",
                    "Do not treat feedback as a ticketing or grade-correction workflow.",
                    "Handle suggestions as confidential because faculty may type sensitive information by mistake.",
                ],
                "actions": [
                    {
                        "name": "Apply Filters",
                        "does": "Narrows the dashboard and summary counts using your authorized tenant and campus scope.",
                        "when": "Use it to review one campus, rating, date range, faculty user, page feature, or suggestion status.",
                        "avoid": "Do not assume filters can override your RBAC scope.",
                        "result": "Only matching in-scope feedback remains visible.",
                        "editable": "Feedback records are not changed.",
                    },
                    {
                        "name": "Export CSV",
                        "does": "Downloads the currently filtered in-scope feedback rows as CSV.",
                        "when": "Use it for authorized review or reporting.",
                        "avoid": "Do not share exported suggestions in unsecured channels.",
                        "result": "The export is audited and formula-like text is neutralized.",
                        "editable": "No feedback records are changed.",
                    },
                ],
                "avoid": "Do not copy confidential suggestion text into ordinary logs, email threads, or public documents.",
                "next_step": "Use the feedback trend to improve the related Faculty Portal page or guide text.",
            },
            {
                "code": "orientation-feedback",
                "title": "Orientation Feedback Surveys",
                "audience": "Superadmin and explicitly authorized orientation facilitators",
                "permissions": [
                    "orientation_feedback.view",
                    "orientation_feedback.manage",
                    "orientation_feedback.start",
                    "orientation_feedback.close",
                    "orientation_feedback.cancel",
                    "orientation_feedback.view_analytics",
                    "orientation_feedback.export",
                ],
                "purpose": "Runs separate QR-based Faculty and Academic Heads orientation surveys and reports answers without respondent names.",
                "menu_path": "Admin Portal -> Tools -> Orientation Feedback",
                "steps": [
                    "Set the correct tenant and campus scope, then create the required survey type.",
                    "Review the title, orientation time, eligible roles, question wording, and required items while the survey is a draft.",
                    "Start the survey to freeze its question and eligible-user snapshots and activate the public QR link and registered-email verification codes.",
                    "Display the facilitator screen and monitor only the aggregate completed count.",
                    "End the survey immediately after the response period, or cancel it with a clear reason when the event cannot continue.",
                    "Open aggregate analytics after closure. Detailed results and CSV become available only after at least five completed responses.",
                ],
                "check_first": [
                    "Confirm the selected tenant and campus before creating or opening a survey.",
                    "Confirm Faculty and academic-head roles are active and correctly scoped; inactive accounts may still respond when their qualifying role remains active.",
                    "Confirm the public wording says identity is used for eligibility and duplicate prevention while answers are reported without names.",
                ],
                "actions": [
                    {
                        "name": "Start Survey",
                        "does": "Freezes the eligible roster and published question snapshot and activates registered-email OTP verification.",
                        "when": "Use it when the facilitator is ready to accept responses.",
                        "avoid": "Do not start before verifying the survey type, role eligibility, scope, and wording.",
                        "result": "The QR/public link accepts one response per eligible user for this survey session.",
                        "editable": "Published wording and scoring are no longer editable.",
                    },
                    {
                        "name": "End Survey",
                        "does": "Stops new validation and submission immediately and preserves completed responses.",
                        "when": "Use it at the end of the response period.",
                        "avoid": "Do not expect already validated respondents to receive a grace period.",
                        "result": "Aggregate analytics and export become available.",
                        "editable": "Historical question meaning remains frozen.",
                    },
                    {
                        "name": "Cancel Survey",
                        "does": "Stops responses immediately, records the required reason, and preserves existing submissions.",
                        "when": "Use it only when the session should not count as an official completed survey.",
                        "avoid": "Do not cancel merely to edit or reopen a published survey.",
                        "result": "Analytics and exports are clearly marked Cancelled.",
                        "editable": "Cancelled sessions cannot be reopened in this release.",
                    },
                ],
                "avoid": "Do not ask for respondent passwords, expose participation identities beside answers, or treat email-only validation as strong authentication.",
                "next_step": "Review aggregate trends and anonymous comments without trying to identify individual respondents.",
            },
        ],
    },
    {
        "code": "academic-performance-insights",
        "title": "Academic Performance Insights",
        "purpose": "Reviews authorized class performance, learning patterns, assessment alignment and Gradebook-converted assessment results.",
        "how_to_open": ["Open Admin Portal > Grading > Academic Performance Insights."],
        "check_first": ["Select the authorized academic year, term and class scope. Direct DENY and tenant/campus/supervised-faculty boundaries apply.", "Assessment tables use released Quiz and Examination measures converted through official Gradebook definitions. Historical, missing or mismatched definitions are not described as current results."],
        "actions": [{"name": "Choose a dashboard tab and filters", "does": "Shows Performance Overview, Exam Comparison, or Formative-Summative Alignment for the selected authorized scope.", "when": "After selecting the class and period filters.", "avoid": "Do not compare incompatible templates or infer a value when an assessment measure is unavailable.", "result": "Tables, charts and neutral observations use the same authorized source measures; drilldowns recheck access.", "editable": "Read-only analytics; signed generation state is verified before use."}],
    },
]


def _is_superadmin(user, *, tenant_id: int | None, campus_id: int | None) -> bool:
    if getattr(user, "is_superuser", False):
        return True
    return PermissionService._scoped_user_roles(
        user,
        tenant_id=tenant_id,
        campus_id=campus_id,
    ).filter(role__code="SUPER_ADMIN").exists()


def build_admin_help_sections(*, user, tenant_id: int | None, campus_id: int | None) -> list[dict]:
    permission_codes = PermissionService.get_effective_permission_codes(
        user,
        tenant_id=tenant_id,
        campus_id=campus_id,
    )
    is_superadmin = _is_superadmin(user, tenant_id=tenant_id, campus_id=campus_id)
    visible_sections = []
    for section in ADMIN_HELP_SECTIONS:
        if section.get("superadmin_only") and not is_superadmin:
            continue
        topics = section.get("topics")
        if topics is None:
            topics = [
                {
                    key: deepcopy(value)
                    for key, value in section.items()
                    if key not in {"code", "title", "superadmin_only"}
                }
                | {"code": section["code"], "title": section["title"]}
            ]
        visible_topics = []
        for topic in topics:
            required = set(topic.get("permissions", []))
            if required and not (required & permission_codes):
                continue
            visible_topics.append(deepcopy(topic))
        if visible_topics:
            visible_section = deepcopy(section)
            visible_section["topics"] = visible_topics
            visible_sections.append(visible_section)
    return visible_sections
