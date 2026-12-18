# Wyse Rip Remote

This single-station interface reuses the classic Rip Remote v0.25.27 shell, drive-card markup and styles from the [Rip Manager project](https://github.com/adamrfreeman644/Rip-Manager). It preserves Dashboard, Stats and Settings. **Add Disc** opens the full-screen wizard in place of the former entry form, not a separate menu section. `/scan` remains usable as a direct phone shortcut.

The wizard guides barcode/title selection, title details, disc details, and drive tray control without requiring cover photos. Barcode mode keeps the software keyboard closed by default for handheld scanners; Show keypad enables numeric entry. It submits exactly one explicitly selected A–D drive only when **RIP** is pressed. It does not automatically queue other inserted discs. The familiar drive keys and connection indicator represent only the Wyse. No transcoding, sorter, mover or web downloader is added. A separate deployment can keep its existing Discord worker.

## Install

Place `dashboard.html`, `scan_wizard.html`, `wyse_rip_remote.py`, and `wyse_rip_wizard.py` in one root-owned directory. Use the installed MIS virtual environment, put the existing MIS checkout on `PYTHONPATH`, and launch `uvicorn wyse_rip_remote:app` from the overlay directory. Set MIS environment variables in a protected environment file, not the checkout.

Verify the administrator-assigned stable optical mappings A–D. Configure `MIS_STAGING` on a dedicated mounted filesystem, with startup blocked if that mount disappears, and give `MIS_STATE` and `MIS_MEDIA` dedicated writable locations. Do not start a second service against the same drives. Confirm the existing service has no active or armed job before switching it.

The overlay retains the existing MIS authentication; drive operations and wizard RIP require a same-origin request. Reusing a wizard request ID with the same details retrieves the existing job instead of starting another one. The old auto-arm route is disabled only in the overlay. Existing state and jobs are not migrated or rewritten.

Run `node wyse/test-scan-wizard.mjs` from the repository root for a mocked flow test. It does not operate a camera or disc. After installation verify authenticated Dashboard and `/scan`, drive status, and that automatic arming is rejected, before testing with a real disc. Hardware mappings, credentials and private deployment details are not part of this repo. Do not expose the basic-auth HTTP endpoint directly to the internet.
