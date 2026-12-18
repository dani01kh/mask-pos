# Mask POS Updates

This version adds GitHub-based updates.

## One-time setup

Install this updater-enabled version manually once on each POS computer.
After that, future packaged releases can be installed from inside Mask POS:

Settings -> App Updates -> Check for Updates

If an older app says the installer did not confirm it was ready, use
`MaskPOS-Update-Recovery.cmd` from the GitHub release. Open it while Mask POS
is running so it can find the installed app. Close Mask POS normally when the
recovery tool prompts you. If Mask POS is already closed, select the
`MaskPOS.exe` you normally use. The tool reuses a verified download or
downloads the latest release, then installs it and reopens the app.

## Release workflow

1. Increase `APP_VERSION` in `app_update.py`.
2. Build the packaged app with PyInstaller.
3. Create the update ZIP:

   ```powershell
   .\scripts\make_update_zip.ps1 -Version 1.1.0
   ```

4. On GitHub, create a new Release tag like `v1.1.0`.
5. Upload `release\MaskPOS-v1.1.0.zip` as a release asset.

The app checks GitHub Releases and downloads the ZIP asset from the newest release.

Updates require the release asset's SHA-256 digest. The installer waits for the
old process to exit, backs up every application entry it replaces, and checks a
nonce-bound startup acknowledgment from the new process. Startup failure restores
the previous application files. Application startup must remain compatible with
the existing database: this rollback does not undo schema migrations.

Run `./scripts/verify_local.ps1` before building. This runs isolated Python,
Cloudflare-worker, and Windows-installer failure tests. It does not use the live
database, cloud service, printers, or installed application.

The package builder excludes database files and produces a `.sha256` sidecar.
SHA-256 verifies downloaded bytes; it does not replace Windows code signing.
Production releases still need the publisher's signing certificate and a pilot
on the actual register/printer hardware.

## Protected Local Files

The updater does not replace local store data or settings:

- `pos.db`
- `pos_config.json`
- `cloudflare_pos_config.json`
- `cloud_sync_device.json`
- `config.json`
- `cashier_recovery.json`
- `pending_exchange_credit.json`
- `.restore_pending.json`
- `backups/`
- `data/`
- `receipts/`
- `reports/`

Do not upload live database files or private config files to GitHub Releases.
