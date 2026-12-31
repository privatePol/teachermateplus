# Check assessments with TMP ScanDesk

1. In the Faculty Portal, open **Assessment Checking → TMP ScanDesk**. Choose the correct class and a released examination or existing Grade Book activity. A paper quiz needs its A–D key the first time it is set up.
2. For generated examinations, get the QR copies from **Personalized Answer Sheets**. Select the class or individual students. Print the PDF on Letter at **Actual Size (100%)**. Downloading again keeps the same QR. Use the authorized replacement action for a sheet that needs a new QR.
3. Select **Open ScanDesk** and **Approve connection**. Verify the assessment title, then select **Start Scan**. Candidate 0.5.7 queues completed authorized batches automatically. Use **Synchronize Results** if a batch needs manual attention. Resolve a paused transfer under the same assessment.
4. Open **Review results** to check student identities, missing sheets, scores and exceptions. Verify the original papers or evidence, select the checked results and confirm them together. Review the Grade Book activity and complete the separate posting undertaking when ready.

Manual exam printing remains available. Use **Advanced options** for a replacement, special sitting, device management or manual recovery.

## Working through a class

Choose the exam or activity and section in TMP ScanDesk. For a formative key, select A–D for each question or preview and apply a pasted sequence. Save when the answer count reaches the required number.

The scanning dashboard shows how many eligible students have current results in TeacherMate+. Choose a status card to filter the class table. For an exception, compare the result with the original sheet or retained scan. Use the bulk toolbar to verify only checked sheets in the current view. Review the exact Grade Book activity and complete the separate faculty undertaking before posting.

View the posting receipt for new scores and the current eligible class total. **Previously posted** identifies earlier receipts. **Remaining** shows students still without a grade from this assessment. Open **Receipt and posted scores** for transaction exclusions and conflicts. Use **Quick Guide** when you need help.

## Class progress and review filters

The ScanDesk page shows the current campus and academic term. Use the campus selector when more than one campus is authorized. TMP remembers **Course and section**, **Assessment type** and **Grading period** for your current campus and term. Choose **Reset Filters** to return to the default view. In the assessment, **Synchronized** counts students with results received by TeacherMate+. Check the desktop for transfers still waiting.

For an eligible generated exam, **Answer key ready** means TMP already has the saved keys for the issued revision and sets. Scan the issued Set A and B sheets together. Checking can continue after normal material download expiry. If you need more paper or see a release or assignment message, contact the examination office. A closed Grade Book is reported separately on the posting page.

In **Review results**, choose a status card to filter the class. **All results** brings the class view back. Use **Needs review** for unresolved marks and **Missing sheets** for students without a current synchronized result. Complete the separate faculty posting undertaking after verification. Use **Receipt and posted scores** to inspect the posting history.

## Open ScanDesk

From a faculty assessment, select **Open ScanDesk**, then **Approve connection** in the same tab. Allow your browser to open ScanDesk if prompted. Check the assessment title and verified connection badge in ScanDesk before starting. Use **Synchronize Results** when the saved batch is ready.

If TeacherMate+ cannot verify a saved connection, ScanDesk shows the saved, expired or unavailable state. ScanDesk 0.5.6 can start a batch offline while its saved connection is valid. Reopen the assessment to renew authorization when necessary. If authorization expires during a transfer, ScanDesk keeps that sheet. Reconnect to the same assessment to synchronize it. Use the same assessment and operator to synchronize previously authorized captures.

**Advanced Settings** contains manual pairing, scanner configuration, recovery and selective evidence. For manual recovery, generate a single-use code in the assessment's ScanDesk device page. Verify the assessment you intend to use before synchronizing.

## Workstation setup

Build candidate 0.5.6 alongside the retained 0.5.2 through 0.5.5 packages. The 0.5.4 installer is version-specific. Switch to 0.5.6 only under a separate workstation installation gate. After upgrading, open the assessment and approve the connection once to refresh the saved authorization for capture. Workstation IT can provision the protocol and exact approved HTTPS origins using `InstallAssessmentLaunch054.ps1` in an administrator-controlled location. Preserve the existing registration before any authorized switch from 0.5.3. The installer refuses to overwrite a protocol registered to another executable. The system certificate store and normal HTTPS validation continue to apply.

The original tab checks for the workstation and submits the explicit authorization from the same authenticated session. The loopback POST grant requires the workstation verifier, expected faculty and assessment, approved HTTPS origin and current permissions. When a credential has recorded origin provenance and the workstation proves possession, its successor activates and retires it in one transaction. Credentials without recorded provenance follow their existing expiry and revocation rules.

## Staging static asset verification

Gate 5G.7 recorded incomplete styling on the isolated HTTPS listener. Django page markup changes cannot repair an Nginx asset route. The local source sets `STATIC_URL` to `/static/` and `STATIC_ROOT` to `BASE_DIR / "staticfiles"`. The checked-in ScanDesk intake include covers result and evidence routes. It does not define static delivery for the isolated listener.

Under a separately authorized staging check, take the exact stylesheet URL emitted by the page and request it from both the ordinary staging listener and isolated port 8443 using verified TLS. Compare response code, CSS content type and file checksum. If only 8443 fails, inspect the isolated master’s effective `location /static/`, alias target, permissions and collected file. Mirror the working staging static mapping in the isolated staging virtual host if the difference is confirmed. Do not change a shared or production location. Local static discovery passed. The live listener mapping and precise cause remain unverified.

## Review and posting trace

When preparing Grade Book posting, match the activity ID as well as its title, period, component and maximum. The confirmation repeats the target and shows how many selected sheets have completed saved faculty reviews. Expand the batch section for per-sheet operator, capture and synchronization times. Review details retain original scans, physical rescans and recognition reruns. Before posting a result, compare its responses and student identity against the physical sheet or retained original image. Enter what you checked in the review reason and select the capture approval checkbox. Leave the result pending if the original is unavailable or any response remains unresolved. This approval permits academic use while historical authorization remains unverified. All displayed times use Asia/Manila. Capture time comes from the workstation. The listed operator is associated with the device credential. Server receipt and image storage times describe when TMP received the data. Historical sheets with missing details show **Not recorded**.

## Confirm several checked results together

Open the assessment review workspace. Start with **Needs review** for exceptions. For ordinary sheets, expand **View responses and evidence** and compare the responses and student identity with the retained original image or physical sheet.

Select the checked results individually, or use **Select all eligible** after checking every ready result shown by the current filters. Use **Go to confirmation**, describe what you checked, tick the verification declaration and choose **Confirm selected results** once. The shared reason is saved with each confirmation. If a result changed, check its current revision and select it again. Resolve exceptions and corrections in the individual review page.

Confirming results does not verify historical capture authorization or post grades. Use **Prepare Grade Book posting** and its separate undertaking when ready to post.
