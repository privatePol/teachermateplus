# CML submission email notifications

Implementation session: `TMP-CML-EMAIL-01`, worktree `D:\tmp_branches\cml-email-notification`, branch `feat/cml-email-notification`, baseline `95e99b8077b747a4bf1c8e9654c40d4daaa86cdb`. This document describes the local candidate; it is not deployment or SMTP acceptance evidence.

## Latest gate: lease ownership remediation — 2026-12-08

**PASS for the focused lease/send defect.** Independent review's P2 reproduction was confirmed before the correction: Worker A paused during preparation, its lease expired, Worker B reclaimed and completed, then A resumed. The regression failed with **2 locmem messages**, final SENT, attempt count 2 (1 test, 1 expected failure, 0.378 seconds). With the correction the identical test produces **exactly 1 message**, B sent=1, A sent=0, final SENT, attempt count 2.

The prior preflight preceded message preparation; completion fencing protected the database but could not retract A's stale email. The correction adds fresh authorization and conditional ownership renewal after preparation and after SMTP connection setup, and ownership checks at SMTP write boundaries. Renewal requires matching delivery/token, PROCESSING and an unexpired lease in one UPDATE. It cannot revive a superseded/terminal claim. SMTP reads and partial writes share a monotonic total budget; a per-operation socket timeout alone is not treated as that budget. See the worker section below for the guarantees and residual SMTP limits.

Changed in this remediation only: `apps/enrollment/notifications.py`, `apps/enrollment/tests_cml_notifications.py`, this document. No worker-command, model, migration, template, setting or authorization-service changes. The existing CML implementation remains unstaged. No new files were introduced by this remediation.

Validation: **65/65 passed in 16.182 seconds, 0 failures, 0 errors, 0 skips**. This comprises the entire now-48-test CML suite (11 new regressions in this gate), eight existing Admin CML tests and nine existing Faculty normal/AJAX/CML/ownership tests. Regressions cover exact A/B replacement, expired ownership, atomic renewal races, valid renewal, authorization/feature/email changes during preparation, mocked SMTP success, slow multiline replies, over-budget setup, socket ownership rejection, post-setup replacement, stale completion, retry recovery and autocommit during network operations. The known broader palette assertion was not rerun or changed. Expected access-test 403/404 messages occurred; no Python or system-check warnings were reported.

Executed the following using the interpreter and isolated settings documented in the earlier validation section:

```powershell
& $cmlPython -B manage.py test apps.enrollment.tests_cml_notifications.CMLNotificationTests.test_paused_preparation_cannot_send_after_replacement_worker_sent --settings=apps.enrollment.test_settings --noinput --verbosity 1
# Above was the pre-fix reproduction (2 messages, expected failing assertion).
$faculty = 'apps.faculty_portal.tests_assignment_acceptance.FacultyAssignmentAcceptanceTests.'
$cmlLeaseLabels = @(
  'apps.enrollment.tests_cml_notifications'
  'apps.admin_portal.tests_class_list_change_requests'
  ($faculty + 'test_faculty_can_request_remove_student_from_class_when_faculty_allowed_mode_is_enabled')
  ($faculty + 'test_faculty_can_request_add_student_with_manual_reference_without_student_match')
  ($faculty + 'test_faculty_class_list_add_dropdown_excludes_students_already_enrolled_in_current_class')
  ($faculty + 'test_faculty_can_remove_pending_class_list_change_request_from_recent_requests')
  ($faculty + 'test_faculty_can_submit_add_request_via_ajax_without_page_refresh')
  ($faculty + 'test_faculty_can_submit_remove_request_via_ajax_without_page_refresh')
  ($faculty + 'test_faculty_can_cancel_pending_request_via_ajax_without_page_refresh')
  ($faculty + 'test_faculty_cannot_request_class_list_change_for_unassigned_class')
  ($faculty + 'test_class_list_page_shows_search_help_and_remove_confirmation_prompt')
)
& $cmlPython -B manage.py test @cmlLeaseLabels --settings=apps.enrollment.test_settings --noinput --verbosity 1
& $cmlPython -B manage.py check --settings=apps.enrollment.test_settings
& $cmlPython -B manage.py makemigrations --check --dry-run --settings=apps.enrollment.test_settings
& $cmlPython -B manage.py migrate --plan --settings=apps.enrollment.test_settings
git diff --check
git diff --stat
git diff
git status --short
```

The combined test invocation was expanded by a one-off AST selector; no workflow runner was installed or used. `check` reported zero issues; migration drift reported no changes; the full plan was read against the isolated empty memory database. Test schema application occurred only in `cml-validation.sqlite3`, and the test runner destroyed that disposable database. Standalone synthetic socket probes also confirmed four SMTP writes on acceptance, a 60-second total multiline-reply deadline, and an 8-second partial-write deadline (four of six mock bytes completed). These probes used in-memory sockets, never a live SMTP server.

No new migration is needed. Real SMTP/TLS/inbox and MariaDB/InnoDB acceptance remain unverified. No normal database, original DEB checkout, handoff/changelog, staging, commit, push, deployment, restart, additional worktree or remote-server operation was authorized or performed. Next: targeted independent read-only re-review of this lease/send correction.

## Behavior and configuration

Configuration Management > Configurable Features exposes **CML Change Request Email Notification**. The setting key is `FEATURE_CML_CHANGE_REQUEST_EMAIL_ENABLED`, default **OFF**. Existing `SystemSettingService` conventions apply: an active tenant setting overrides the global fallback. No new settings model or hard-enabled behavior is introduced.

Only `ClassListChangeRequestService.create_request()` queues submission deliveries, after all Add/Remove items exist and within the same transaction. Both Faculty normal and AJAX paths use this service. No email is sent in the HTTP process. Other database connections can see delivery intent only after commit. Rollback removes the request/items/outbox together. SMTP failures affect delivery state, never the already committed request.

Only recipients eligible at submission receive delivery records. There is no historical scan, no recipient backfill, and no creation on model save, page view, approval, rejection or cancellation. A request submitted while OFF never acquires notification rows when subsequently enabled. Zero eligible recipients produce no email rows.

Disabling pauses unsent queued deliveries without spending new attempts. Re-enabling resumes those existing rows, within their original retry budget, only if their request remains Pending, scope still matches, recipient is still authorized and their normalized email identity is unchanged. Requests reviewed/cancelled before dispatch, revoked recipients and changed email identities are permanently SKIPPED. Fixing those later does not resurrect notifications. SENT is terminal. An already running SMTP call cannot be recalled by a setting or authorization change.

## Authorization and confidentiality

Recipients must have active accounts and active `CAMPUS_ADMIN` roles/assignments covering the request tenant and campus. Candidate scope uses existing PermissionService NULL-scope conventions; it then requires matching `ScopeService.build_scope()` and actual visibility through `AdminScopeService.scoped_class_list_change_requests()`. NULL/global roles do not bypass these checks. Department restrictions and active academic/entity visibility remain authoritative. Global admin, superuser, registrar and faculty status alone never selects a recipient.

All three effective permissions are required: `admin_portal.access`, `class_list_change_requests.view`, `class_list_change_requests.review`. `PermissionService` enforces scoped and global direct DENY, including for superusers. Recipients, assignments, visibility, email validity/identity and request scope are rechecked before each dispatch. Existing student/enrollment scope is checked when building intent and before delivery. No shared RBAC or scope service was changed.

Each message has one To address, no CC/BCC, and normalized addresses are deduplicated. Subjects contain only request ID, campus and request type. Errors/command output contain fixed outcome codes or counts, never raw SQL/SMTP errors, recipient addresses, student details or faculty remarks. The console backend is refused to prevent body disclosure into cron logs. Submission snapshots contain student details in the database and require the same backup/database access protections as existing CML data; there is no public outbox endpoint.

## Email and action link

The CML HTML/plain-text templates reuse the existing green/gold NCBA card, logo utilities, inline logo attachment convention, standard subject prefix and configured sender. They show request ID, campus, faculty full name/email, course code/title, section code/name, academic year/term, request type, status **at submission**, remarks and every affected student (including middle names). Manual references remain identified; missing numbers/names are explicitly labelled. The form preserves a missing manual name for the snapshot; existing request-item fallback remains unchanged for the review UI. HTML escapes all supplied content; plain text retains literal text.

The action is **Review Class List Change Request**, built from configured `SITE_URL` and the existing authenticated named review route. Validated request tenant/campus IDs become `scope_tenant_id` and `scope_campus_id` query parameters. No URL grants access; normal login, permissions and object selectors remain required. Missing/invalid SITE_URL fails the delivery safely with a bounded retry. URLs are never hardcoded.

## Worker and later deployment

Exact command:

```sh
python manage.py process_cml_email_notifications --limit 100
```

After separately approved schema application, SMTP/SITE_URL verification and feature enablement, schedule this command **every minute** using the existing deployment virtualenv, environment and working directory. Suggested entry following the repository's current cron conventions (documentation only; not installed):

```cron
* * * * * flock -n /run/lock/teachermateplus-cml-email.lock bash -lc 'cd /opt/teachermateplus && set -a && source /etc/teachermateplus/teachermateplus.env && set +a && /opt/teachermateplus/.venv/bin/python manage.py process_cml_email_notifications --limit 100' >> /var/log/teachermateplus/cml_email.log 2>&1
```

The normal target is within one scheduler minute, subject to SMTP latency, worker availability and queue size. No new dependency or infrastructure is needed. The optional scheduler flock avoids overlapping invocations; database atomic claims independently protect each recipient delivery. `--limit` accepts 1–1000 rows (default 100). Disabled tenants do not consume that active dispatch limit.

An atomic conditional update grants a UUID token and five-minute lease. After message preparation, the worker rechecks feature state, authorization, email identity and request visibility, then conditionally renews only the same unexpired PROCESSING token. Expired/replaced tokens and terminal SENT rows cannot renew. The SMTP path serializes MIME/attachments before this gate and repeats the authorization/renewal gate after connection setup. Each subsequent SMTP socket write also validates/renews ownership atomically; there is no database transaction or row lock held across network operations.

The ten-second timeout is a **per-socket-operation** limit, not a total SMTP transaction limit. CML SMTP delivery additionally uses one **60-second monotonic deadline**, starting before connection setup and retained across message writes and reply reads. Each partial write and underlying buffered read gets at most the remaining budget, including TLS sockets and slow multiline replies. The five-minute ownership lease exceeds this payload-I/O budget with ample margin. DNS/TLS/auth setup uses the configured Django SMTP backend and may itself return after the deadline; such a return cannot proceed to message transmission because the deadline and ownership are checked again. A stalled setup is not claimed to be forcibly interrupted by this wrapper. The connection closes directly without an extra QUIT exchange after the attempt. No new dependency, schema, scheduler or shared authorization behavior is involved.

Completion still requires the same token, PROCESSING state and an unexpired lease. Expired claims can be retried; stale owners cannot finalize newer ownership. Maximum five claimed attempts, with 1/2/4/8-minute retry waits after unsuccessful attempts. Renewals do not consume attempts. Failed recipients retry independently; successful recipients are never requeued. A crashed fifth attempt becomes FAILED/retry_exhausted after lease expiry. Exhausted/Skipped deliveries have no automatic reset or resend mechanism in this scope.

SENT means backend acceptance, not inbox receipt. SMTP acceptance followed by a crash before database completion can duplicate a later retry. Exactly-once SMTP delivery is not claimed: SMTP does not participate in the database token protocol, and data already handed to a socket/SMTP server cannot be recalled. The checks fence new transport writes at their application boundary; they cannot atomically fence remote server acceptance or undo in-flight I/O under process suspension. Deduplication is per request ID; repeated faculty POSTs that create distinct requests remain distinct submission events. Permissions/configuration can change after the final authorization check while a network call is already in progress.

## Additive migration

`apps/enrollment/migrations/0007_cml_email_delivery.py` creates only `enrollment_classlistchangeemaildelivery`. Dependencies: enrollment `0006_classlistchangerequest_classlistchangerequestitem_and_more`, tenants `0005_enable_existing_sis_api_feature`, and swappable `AUTH_USER_MODEL` (accounts `0001_initial` in this project). Existing CML request/item schemas and data are unchanged; no data migration or backfill.

| Fields | Type / default / nullability |
| --- | --- |
| id | BigAutoField primary key, non-null |
| created_at, updated_at | DateTime, auto_now_add / auto_now, non-null |
| request, recipient, tenant, campus | Required protected foreign keys; no defaults |
| event | Char(16), default SUBMITTED, non-null |
| recipient_email | Email(254), required normalized submission address, non-null |
| submission_context | Required JSON submission snapshot, non-null; no default |
| status | Char(12), default PENDING, non-null |
| attempt_count | PositiveInteger, default 0, non-null |
| last_attempt_at, next_attempt_at, sent_at, claimed_until | Nullable/blank DateTime, default NULL |
| claim_token | Nullable/blank UUID, default NULL |
| outcome_code | Char(48), blank allowed, implicit empty string, non-null |

Unique constraints: `uq_cml_email_recipient` on (request, event, recipient), and `uq_cml_email_address` on (request, event, recipient_email). Indexes: `idx_cml_email_due` on (status, next_attempt_at), `idx_cml_email_lease` on (status, claimed_until), `idx_cml_email_scope` on (tenant, campus, created_at); ordinary primary/FK indexes also apply.

Deploy the schema before enabling the feature or starting its worker. Normal Windows/staging/production migration application and scheduler installation require their own authorization. MariaDB/InnoDB concurrency and real SMTP/browser/inbox acceptance remain separate gates.

## Synthetic example

```text
Subject: NCBA | TeacherMatePlus: Class List Change Request #501 - Synthetic Campus - Remove Student
Request ID: 501
Campus: Synthetic Campus
Requesting faculty: Ada M. Example
Faculty email: faculty@example.invalid
Course: SYN101 - Synthetic Course
Class / section: SYN-1A - Synthetic Section
Academic year: AY 2026-2027
Term: 1ST - First Term
Request type: Remove Student
Status at submission: Pending
Faculty remarks: Please verify these synthetic class-list entries.
Affected students (4):
1. SYN-001 - Example, Student One
2. SYN-002 - Example, Student Two
3. SYN-003 - Example, Student Three
4. SYN-004 - Example, Student Four
Review Class List Change Request:
https://tmp.example.invalid/admin-portal/enrollment/class-list-change-requests/501/review/?scope_tenant_id=1&scope_campus_id=1
```

## Validation evidence — 2026-12-08

Gate verdict: **PARTIAL** because one existing broader configuration-page assertion fails. Implementation and all **37 new CML tests** passed. The combined selection ran **120 tests in 30.313 seconds: 119 passed, 1 failed, 0 errors, 0 skips**. No CML failure is known. An earlier development run passed 32/32 in 8.574 seconds; that smaller run is not added to the final count.

The sole failure is `apps.admin_portal.tests_assignment_acceptance.AdminFacultyAssignmentAcceptanceViewTests.test_configurable_features_renders_standard_cards_for_targeted_sections`, line 1161. It expects `.settings-card:nth-of-type(19n + 1) .card-header` inside the HTML response. The approved baseline template loads `static/admin_portal/feature_settings.css`, where the palette rules live. The untouched test and an in-memory loader override containing the exact `git show HEAD:templates/admin_portal/tools/configurable_features.html` source reproduce the same failure (1 test, 1 failure, 0 errors/skips, 0.762 seconds). A candidate-only reproduction also failed identically (1 test, 0.618 seconds). No baseline template/test/CSS fix was made and no source checkout was switched for these reproductions.

New tests: 29 notification/authorization/content/retry tests, 5 real-transaction/concurrent-worker tests, 3 actual configuration-page save/audit/scope tests. Existing coverage in the combined selection: 8 Admin CML workflow tests, 9 Faculty normal/AJAX/CML/ownership tests, 7 configurable-feature regressions, nullable-scope/direct-DENY and email-assets tests, the shared notification tests, and correction reminder/outbox tests. Expected 403/404 access-test log messages occurred; no Python warning or Django system-check warning was reported.

Interpreter used (existing environment; no installation):

```powershell
$cmlPython = 'D:\codex-worktrees\TMP-Grade-Filters-Performance\.validation-env\Scripts\python.exe'
$env:DJANGO_LOG_DIR = 'D:\tmp_branches\cml-email-notification\logs'
$env:CML_DISPOSABLE_TEST_DB = 'D:\tmp_branches\cml-email-notification\cml-validation.sqlite3'
```

All invocations ran from the authorized CML worktree. `apps.enrollment.test_settings` avoids dotenv, replaces the normal database with SQLite memory, uses only the explicitly named disposable test file for multi-connection tests, disables file logging, uses memory media storage and locmem email. The disposable path is guarded against pointing at a normal database. The generated test database was inspected to confirm enrollment 0007 and its table existed, then deleted. No test database is included in the candidate.

Executed management/check commands (all successful):

```powershell
& $cmlPython -B manage.py makemigrations enrollment --name cml_email_delivery --noinput --settings=apps.enrollment.test_settings
& $cmlPython -B manage.py check --settings=apps.enrollment.test_settings
& $cmlPython -B manage.py makemigrations --check --dry-run --settings=apps.enrollment.test_settings
& $cmlPython -B manage.py migrate --plan --settings=apps.enrollment.test_settings
git diff --check
git diff --stat
git diff
git diff --cached --quiet
git status --short --untracked-files=all
```

`check`: zero issues. Migration drift: no changes detected. The migration plan inspected the empty isolated database, so it lists the full dependency chain including enrollment 0007; it is **not** a report of pending migrations in a normal Windows or production database. Normal database migration application was never executed. `git diff --check` passed and the index is empty. Newly created source/templates and synthetic previews were read separately; all 12 new text files passed whitespace inspection and new Python files parsed successfully.

The combined Django test command was constructed by a one-off AST selector (no stored workflow runner). Its expanded invocation is:

```powershell
$faculty = 'apps.faculty_portal.tests_assignment_acceptance.FacultyAssignmentAcceptanceTests.'
$admin = 'apps.admin_portal.tests_assignment_acceptance.AdminFacultyAssignmentAcceptanceViewTests.'
$cmlLabels = @(
  'apps.enrollment.tests_cml_notifications'
  'apps.admin_portal.tests_class_list_change_requests'
  'apps.core.tests_permissions'
  'apps.core.tests_email_assets'
  'apps.notifications.tests'
  'apps.grading.tests_correction_reminders'
  ($faculty + 'test_faculty_can_request_remove_student_from_class_when_faculty_allowed_mode_is_enabled')
  ($faculty + 'test_faculty_can_request_add_student_with_manual_reference_without_student_match')
  ($faculty + 'test_faculty_class_list_add_dropdown_excludes_students_already_enrolled_in_current_class')
  ($faculty + 'test_faculty_can_remove_pending_class_list_change_request_from_recent_requests')
  ($faculty + 'test_faculty_can_submit_add_request_via_ajax_without_page_refresh')
  ($faculty + 'test_faculty_can_submit_remove_request_via_ajax_without_page_refresh')
  ($faculty + 'test_faculty_can_cancel_pending_request_via_ajax_without_page_refresh')
  ($faculty + 'test_faculty_cannot_request_class_list_change_for_unassigned_class')
  ($faculty + 'test_class_list_page_shows_search_help_and_remove_confirmation_prompt')
  ($admin + 'test_admin_can_set_enrollment_ownership_mode_from_configurable_features')
  ($admin + 'test_configurable_features_can_filter_class_override_targets_by_faculty')
  ($admin + 'test_configurable_features_shows_single_device_login_setting')
  ($admin + 'test_configurable_features_renders_standard_cards_for_targeted_sections')
  ($admin + 'test_configurable_features_can_store_assignment_workflow_settings')
  ($admin + 'test_configurable_features_saves_independent_quitizz_automatic_switch')
  ($admin + 'test_configurable_features_rejects_invalid_non_compliance_notice_timing')
)
& $cmlPython -B manage.py test @cmlLabels --settings=apps.enrollment.test_settings --noinput --keepdb --verbosity 1
```

HTML and plain-text previews in `docs/cml-email-preview.html` and `docs/cml-email-preview.txt` were generated by the actual message builder using synthetic in-memory objects without database access or sending. No browser/email-client visual acceptance, MariaDB runtime test, real SMTP/inbox test, staging/production test or scheduler activation was performed. No subagent, automatic second review, additional worktree, staging, commit, push, deployment, restart or remote Ubuntu operation occurred. `HANDOFF.md` and `CHANGE_LOG.md` were intentionally left untouched under this gate's explicit instruction. The next gate is independent read-only review in a separate Codex session.

Final preservation check: all original `D:\teachermateplus` modified/untracked file hashes, its normal `db.sqlite3`, protected `logs/system.log` and Git index matched the gate-start baseline. The CML worktree has no normal `db.sqlite3`, no remaining disposable test database, and no staged changes; its branch and HEAD remain exactly as stated above.
