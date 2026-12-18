# Wyse Rip Remote

A phone-friendly shell for a physical ripping node. It keeps the compact Rip Remote desktop and phone layout, including Dashboard, Scan, Stats, and Settings. The interface uses the existing MIS scanner and authenticated optical worker. It does not add a transcoder, sorter, mover, or web downloader. Deployments can keep any Discord downloader on its existing, independently managed service.

## Install

Place `dashboard.html` and `wyse_rip_remote.py` alongside one another in a new, root-owned directory. Use the installed MIS virtual environment, put the existing MIS checkout on `PYTHONPATH`, and run `uvicorn wyse_rip_remote:app` from that new directory. Set the existing MIS environment variables in a protected environment file, not in this checkout.

Set up the four physical drive aliases A–D using the host's verified stable device mapping before starting the service. Set `MIS_STAGING` to a dedicated mounted filesystem; do not allow fallback to a local disk if that mount goes away. Give `MIS_STATE` and `MIS_MEDIA` separate dedicated writable paths. The Settings page shows mapped slots and staging health; it does not change host drive assignment. Do not run a second instance against the same drives, and check for active or armed jobs before switching services.

The dashboard's read-only data endpoint is `/api/rip-node/status`. Drive eject, close and cancel reuse the native engine, require the existing MIS sign-in and a same-origin request. Unavailable metrics are shown as unavailable. Read speed represents observed output growth rather than a manufacturer-rated drive speed. On startup verify the authenticated homepage, `/scan`, and the status endpoint without issuing an optical command.

This is intended for a trusted local network. Do not expose the MIS basic-auth HTTP endpoint directly to the internet. Existing media paths, passwords, physical device identifiers, and host-specific deployment files are intentionally excluded.
