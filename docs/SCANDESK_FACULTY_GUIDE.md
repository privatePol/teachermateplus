# Open ScanDesk

From a faculty assessment, select **Open ScanDesk**. Allow the browser to open the installed app if prompted. In the default browser, sign in as the same faculty member and select **Connect ScanDesk**. In ScanDesk, verify the assessment title and select **Start Scan**. Select the saved batch and **Synchronize Results** when ready.

**Advanced Settings** contains manual pairing, scanner configuration, batch recovery and selective evidence. For manual recovery, generate a single-use code from the assessment's ScanDesk device page under **Advanced settings**. Existing permissions, protected originals and queue scope still apply.

## Workstation setup

Install candidate 0.5.3 alongside the retained 0.5.2 package. Close the older app on the workstation before opening the candidate. From an administrator-controlled, read-only-for-faculty application directory, workstation IT can run the candidate's local `InstallAssessmentLaunch.ps1` with the executable path and exact approved HTTPS origin(s). Provision only the correct origins for that workstation. The installer sets the Windows protocol handler and machine-level origin allowlist. Keep the normal institutional TLS chain validation. No Django migration is required.

The open link contains a signed launch description. Browser approval requires the same authenticated faculty member and assessment scope. The app opens an exclusive loopback receiver and generates its own verifier. The single-use grant expires after 60 seconds and requires that verifier, the approved HTTPS origin and current academic scope. The verifier and DPAPI-protected device credential stay out of launch URLs. If an approval expires, reload the assessment and select **Open ScanDesk** again.
