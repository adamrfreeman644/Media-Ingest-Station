# Media Ingest Station (MIS)

One Ubuntu VM on Byte-Me runs the scanner, dashboard, disc worker and optional Discord inbox. Open the dashboard on the MacBook and the scanner on the phone.

- **Dashboard** shows Immich Kiosk across the left 70%, the X1C camera at the top right and drive progress underneath.
- **Scan box** reads a barcode, collects front and back photos, and runs local OCR. A barcode lookup supplies candidates. Confirm the title, media type and disc count before inserting discs.
- **Needs review** opens when the main feature, episodes or bonus clips need manual identification. Confirmed tracks can be filed while other tracks stay staged.

This test build reuses Rip Manager's MakeMKV and abcde worker inside the app process. The MIS service below is the only application entry point.

## Ubuntu VM install

Pass the optical USB controller or individual drives through to the VM. Mount the 2 TB staging drive at `/mnt/ripping` and mount the writable Byte-Me Media share at `/mnt/media` using persistent VM mounts. MIS expects the existing numbered library folders on that share. A directory on the VM system disk won't pass the staging mount check.

Install Python 3.11 or newer, the optical and OCR tools, and MakeMKV from its official Linux distribution. Verify that `makemkvcon` is on the service PATH.

```bash
sudo apt install python3-venv ffmpeg eject abcde cdparanoia flac lame tesseract-ocr
sudo useradd --system --home-dir /var/lib/mis --groups cdrom mis
sudo chown -R root:root /opt/mis
sudo python3 -m venv /opt/mis/.venv
sudo /opt/mis/.venv/bin/pip install -r /opt/mis/mis/requirements.txt
sudo install -m 600 /opt/mis/mis/mis.env.example /etc/mis.env
sudoedit /etc/mis.env
sudo install /opt/mis/mis/mis.service /etc/systemd/system/mis.service
sudo systemctl daemon-reload
sudo systemctl enable --now mis
```

Put the repository checkout in `/opt/mis` before running those commands. Give the `mis` user write access to both mounts and access to the optical devices. The Media mount must support hard links within a folder so verified copies can be published atomically without overwriting. For USB bridges, verify that MakeMKV can see the drives as the service user. If using other mount locations, update both the environment file and the service's `RequiresMountsFor` line.

Browse to `http://VM-IP:8090/` for the dashboard or `/scan` on the phone. Sign in with username `mis` and the password from `/etc/mis.env`. Bind to a trusted LAN and use an HTTPS reverse proxy for normal use. Phone live barcode scanning requires HTTPS and native browser barcode support. Manual barcode entry and photo upload are available as fallbacks. Use one worker process.

## Camera and Immich

Set `MIS_IMMICH_URL` to your existing embeddable Immich Kiosk page. Set `MIS_CAMERA_URL` to the browser player page for your X1C feed. For a printer exposing RTSPS, configure a relay separately and give MIS its web player URL. Keep the printer access code in the relay's configuration. Both embeds must allow framing by the MIS origin.

## Test a disc

Start with an empty tray and a single-disc movie. Scan its barcode, photograph both sides, confirm the title and runtime, arm, and insert the disc. A single verified video is copied to the movie folder. With multiple tracks, the longest is imported only if it matches the supplied runtime and no other track approaches feature length. TV track numbering and unlabeled bonuses go through review. Music and audiobook CDs file under their artist or author with ordered disc folders. Unsupported formats can be catalogued.

The first test keeps staged files. Once you have verified your library copies, set `MIS_CLEAR_IMPORTED=1` to clear successfully imported optical staging folders. Review items and failed rips stay staged. MIS arms one box at a time and disarms after a restart.

## Discord inbox

Create a private channel, allow only your account IDs, enable Message Content intent for the bot, and configure the three Discord environment variables. Create `YouTube` on the Media share and add it as a separate library in Jellyfin. Paste a single HTTPS YouTube video or explicit playlist URL for content you can download. MIS files the verified videos by channel, date and title. The bot reports filing completion. Jellyfin detects the files on its next library scan.

## Test build limits

Optical hardware and the camera relay need validation on Byte-Me. Barcode providers and OCR supply evidence, with title confirmation in the scanner. Automatic episode and bonus identification, automatic artwork fetching and hosted AI matching are future work. No provider keys are required for the initial barcode sources.
