# Karaoke Book API

Minimal FastAPI service to import a VirtualDJ catalog, normalize metadata for a karaoke book, and expose simple query and maintenance endpoints.

## Goals
- Parse VirtualDJ database and extract trimmed song records.
- Store both original snapshots and normalized fields.
- Provide endpoints for searching, manual edits, and triggering imports.
- Keep data small and queryable (SQLite recommended).

## Quick start (PowerShell)
1. From project root:
    .venv\Scripts\Activate.ps1
2. Install dependencies:
    pip install -r .\requirements.txt
   For a new installation, initialize configuration as described below before importing or serving songs.
3. Configure `ADMIN_USERNAME` and `ADMIN_PASSWORD` as described below, then run:
    uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
4. Open:
    - API root: http://127.0.0.1:8000/
    - Interactive docs: http://127.0.0.1:8000/docs

## Windows setup script

After installing Git for Windows and Python 3.11+ (with the launcher or Python
on PATH), run from any working directory:

```powershell
powershell.exe -NoProfile -File 'C:\path\to\Salon Tropica\scripts\setup.ps1'
```

The script finds the project from its own location, creates `.venv` only when
missing, validates its interpreter, and runs `pip install -r requirements.txt`.
Internet access or a configured package mirror is needed for missing dependencies.
Repeated runs reuse the environment; broken environments are reported for manual
repair, never deleted. Failures exit nonzero. If local execution policy blocks
the script, follow your machine's approved script policy; no policy is changed
by setup.

Setup reports presence of the configured `KARAOKE_DB_PATH` (default project-root
`karaoke.db`) and project-root JSON files, without reading or changing their
contents. It never initializes configuration, imports data, restores backups,
starts a server or changes the firewall. Follow the displayed verified-backup
restoration instructions for migration, then the production configuration and
readiness steps below. Do not initialize empty settings over a migrated catalog.

## Windows startup script

After setup and verified data restoration, run from any working directory:

```powershell
$env:KARAOKE_DB_PATH = 'C:\SalonTropicaData\karaoke.db' # optional override
$env:VIRTUALDJ_XML_PATH = 'C:\VirtualDJExport\database.xml' # actual source path
powershell.exe -NoProfile -File 'C:\path\to\Salon Tropica\scripts\start.ps1'
# Optional alternative port:
powershell.exe -NoProfile -File 'C:\path\to\Salon Tropica\scripts\start.ps1' -Port 8123
```

The launcher uses the existing `.venv`, resolves paths relative to the project,
and always enforces production mode for this run. Defaults are localhost
`127.0.0.1`, port 8000, one worker and no reload; ports must be 1–65535.
It checks the database and required JSON through the existing read-only readiness
service, refusing missing/invalid settings without creating replacements. XML
availability errors are shown but do not prevent serving an existing catalog.
The interpreter/dependencies must already work; run setup or repair the environment
manually if startup fails.

Existing `ADMIN_USERNAME`/`ADMIN_PASSWORD` process environment values are reused.
Missing values are prompted interactively; the password prompt uses SecureString
and is never echoed, written to disk or placed in server arguments. The server
requires the password in its process environment/memory while running. The launcher
restores previous environment values and the working directory on exit, including
failure/interruption. For unattended invocation, supply credentials securely in
the process environment beforehand; do not put passwords in command lines or files.

Keep the console open and press Ctrl+C for Uvicorn's normal graceful shutdown.
Startup/server failures return a nonzero exit code; normal shutdown and Ctrl+C
return zero. Check diagnostics for an occupied port, unavailable data or missing
dependencies. This script installs no Windows service/task, changes no firewall
rules and performs no import, synchronization, initialization or backup restoration.
The application still needs the HTTPS/reverse-proxy protections below for external
access. Verify authenticated `/api/readiness` after startup.

## Windows update script

Stop Uvicorn and all importer, synchronization, metadata/settings and database
clients first. Keep them stopped until the update and manual readiness checks
finish. Commit or resolve tracked changes yourself; the updater never stashes,
resets, cleans or discards changes. Use the existing working `.venv` and a branch
with a configured GitHub tracking upstream.

```powershell
powershell.exe -NoProfile -File 'C:\path\to\Salon Tropica\scripts\update.ps1' -ApplicationStopped
# Or explicitly confirm without the interactive UPDATE prompt:
powershell.exe -NoProfile -File 'C:\path\to\Salon Tropica\scripts\update.ps1' -ApplicationStopped -ConfirmUpdate UPDATE
```

The script resolves its project root independently of the working directory.
`-ApplicationStopped` is your explicit assurance that every client is stopped;
it also refuses detected project Python processes and process-inventory errors.
Process detection cannot identify every client (for example global Python launched
without the project path), or prevent someone starting a new process. Do not start
clients while updating. No processes are stopped automatically.

Before fetching, it creates and verifies a timestamped backup using the existing
CLI and prints its location and the previous commit ID. It fetches the configured
upstream, checks ancestry and incoming paths, then uses `git pull --ff-only .
<inspected-commit>` against the locally fetched commit. Pinning the inspected
commit avoids a second network fetch racing the checks. Incoming changes to data,
known configuration/XML paths, or existing untracked/ignored files are rejected.
Custom database/source environment settings are retained. The updated commit ID
is printed before installing the updated `requirements.txt` with the existing
virtual environment. No data migration, configuration initialization, server
restart, scheduling or firewall change is performed.

Any failure stops further update steps. The backup may be incomplete if backup
creation itself fails; only use a verified set for recovery. A Git fast-forward
or part of dependency installation may already have succeeded before a later
failure, so do not simply restart or blindly retry. Keep clients stopped, inspect
`git status`, and retain the displayed commit IDs and backup. If needed, recover
the previous code in a separate checkout and reinstall compatible dependencies.
For data recovery follow the offline backup/restore procedure below, with the
intended `KARAOKE_DB_PATH` and project-root JSON destination. Preserve the restore
safety backup. There is no automatic Git/data/dependency rollback. After success,
start manually and verify authenticated readiness and catalog visibility.

## Administrative access

Set both environment variables before starting the server. There are no default
credentials. In PowerShell, prompt without putting a password in command history:

```powershell
$adminCredential = Get-Credential -Message 'Choose the Salon Tropica admin credentials'
$env:ADMIN_USERNAME = $adminCredential.UserName
$env:ADMIN_PASSWORD = $adminCredential.GetNetworkCredential().Password
uvicorn app.main:app --reload --host 127.0.0.1 --port 8000
```

Use a nonempty username without a colon and a strong, nonempty password. Browsers
prompt for HTTP Basic credentials on the dashboard and API documentation. API
clients must send an HTTP Basic Authorization header for administrative requests.
Do not commit credentials or place them in URLs.

Only `GET /api/catalog/songs` and `GET /health` are public. Every other route,
including documentation and future routes, requires authentication. Missing or
empty credential configuration disables administrative access with HTTP 503;
missing/invalid request credentials receive HTTP 401 with a Basic challenge.

HTTP Basic encodes credentials; it does not encrypt them. **Production access
must use HTTPS**, with TLS terminated by a trusted reverse proxy or the server.
Keep Uvicorn bound to loopback/private access behind that proxy, restrict direct
network access, forward the Authorization header, and do not use `--reload` in
production. Plain HTTP is for local loopback development only.

## Production on Windows

Run from the project root using the existing virtual environment, without
`--reload`. Configure the Windows service/task account's environment before
starting Python (PowerShell variables below last only for that session):

```powershell
$env:KARAOKE_ENV = 'production'
$adminCredential = Get-Credential -Message 'Production admin credentials'
$env:ADMIN_USERNAME = $adminCredential.UserName
$env:ADMIN_PASSWORD = $adminCredential.GetNetworkCredential().Password
$env:KARAOKE_DB_PATH = 'C:\SalonTropicaData\karaoke.db'
$env:VIRTUALDJ_XML_PATH = 'C:\VirtualDJExport\database.xml'
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --proxy-headers --forwarded-allow-ips 127.0.0.1
```

`KARAOKE_ENV=production` and both admin credentials are required for production.
`KARAOKE_DB_PATH` and `VIRTUALDJ_XML_PATH` are optional overrides, defaulting to
project-root `karaoke.db` and `database.xml`; relative paths use that root. JSON
settings remain at the project root. Restart after changing environment variables.
There is no automatic `.env` loading. The default development mode retains schema
initialization; production startup never creates or repairs the database.

For a new installation, first run `python -m app.configuration init --confirm
INITIALIZE`, then provision the database explicitly with the existing importer
(`python import_virtualdj.py --played-only`) against the intended source. Review
folder exclusions and version overrides before exposing the catalog. For an
existing installation restore missing configuration from a verified backup;
initialization is not a recovery shortcut.

Production lifespan checks reject missing/invalid credentials, missing/unreadable
or incompatible/corrupt SQLite, and missing/invalid/unreadable JSON settings.
XML is deliberately not a startup dependency: a previously imported public catalog
can remain available during an XML outage. Importing the application performs no
database initialization; start it with Uvicorn lifespan enabled (the default).

Authenticated `GET /api/readiness` reports database, credentials, both JSON files
and stable XML availability. It returns 503 for required-component failure; XML
failure alone returns 200 with `status: degraded`, `synchronization_ready: false`
and the stored public catalog still available. Checks are read-only and do not
prove filesystem write permission or guarantee a subsequent operation succeeds.
Readiness is not a public endpoint; send Basic credentials over HTTPS and do not
publish its diagnostic output. Public `GET /health` is liveness only and contains
no dependency details. No probes schedule or execute synchronization.

Keep Uvicorn on loopback; do not bind to `0.0.0.0`. Put a maintained reverse proxy
on the same Windows host in front of it, terminate HTTPS with a valid certificate,
redirect external HTTP to HTTPS, and forward the Authorization header. Trust
forwarded headers only from the actual proxy address; adjust the example only
when the proxy's topology requires it. Restrict administrative URLs at the proxy
to trusted operators/networks where possible. Windows Firewall should allow only
the required proxy HTTPS port externally and block direct access to port 8000.
Do not expose project directories or database/JSON/backup/XML files as static
content. Apply proxy timeouts suitable for manual XML preview and synchronization.

Use a dedicated non-administrator Windows account. Grant it read access to code
and XML, and modify/create/delete access to the SQLite parent directory (journals
and sidecars), JSON parent directory (atomic replacements), writer lock and backup
destination. Deny unrelated users access to credentials, data, settings and
backups. Since JSON and the lock live at the project root, grant the needed file
creation rights there while protecting source files with narrower ACLs. Use local
storage supporting SQLite locking, OS file locks and atomic replacement; ensure
free disk space. Verify permissions as the service account, not an administrator.

Before deployment:

1. Stop administrative writers and external import/database tools. Create a backup
   with `python -m app.backup backup --directory <protected-backup-directory>` and
   verify the reported set with `python -m app.backup verify <backup-set>`.
2. Check the manifest includes all three data/configuration files as present and
   valid; retain a protected off-machine copy. Record source path and service
   environment separately, without placing passwords in logs or Git.
3. Rehearse restoration in an isolated copy of the project with a temporary
   `KARAOKE_DB_PATH`; JSON targets are project-root files, so do not rehearse in the
   live checkout. Follow the offline restore procedure below and retain safety sets.
4. Verify startup, authenticated readiness, public catalog visibility and HTTPS
   access restrictions as the service account. If checks fail, keep clients stopped,
   fix permissions or restore the verified set; never reset configuration to proceed.

## Private remote dashboard with Tailscale

These are manual instructions only. Keep the application on `127.0.0.1:8000`
using `scripts/start.ps1`; do not bind Uvicorn to a LAN/Tailscale IP or `0.0.0.0`.
Tailscale Serve provides the private HTTPS reverse proxy instead of an internet
facing proxy. Do not configure Tailscale Funnel, router port forwarding, or public
inbound rules for ports 80, 443 or 8000 for this setup.

**Install and authorize devices:** On the karaoke PC, download the official
[Windows installer](https://tailscale.com/docs/install/windows), run it, and sign
in through the Tailscale tray icon. Install Tailscale on each authorized remote
computer and sign in with an approved identity in the same tailnet. Approve devices
if your tailnet requires it; protect identities with MFA and revoke lost devices.
Use separate user identities rather than sharing a Tailscale account.

**Restrict access before enabling Serve:** A tailnet administrator should review
[access-control grants](https://tailscale.com/docs/features/access-control/grants)
and allow only the intended operators/devices to reach this karaoke node on TCP
443. Review existing broad grants/legacy ACLs: adding a narrow rule does not remove
broader permission. The initial allow-all policy can expose Serve to every tailnet
device. Serve permissions apply to the whole proxied application, not individual
dashboard URLs. See the [policy examples](https://tailscale.com/docs/reference/examples/grants).

**Enable private HTTPS:** Enable MagicDNS and HTTPS certificates in the tailnet DNS
settings, with administrator approval. Follow the CLI's consent link if prompted;
review it and leave public/Funnel sharing disabled. Certificate machine/domain
names enter public certificate-transparency logs; choose a non-sensitive machine
name. See [HTTPS setup](https://tailscale.com/docs/how-to/set-up-https-certificates).
Start the application normally, then in a separate **Administrator PowerShell** on
the karaoke PC run:

```powershell
tailscale status
tailscale serve status
tailscale serve --bg --https=443 http://127.0.0.1:8000
tailscale serve status
```

Inspect existing Serve configuration before changing it; do not overwrite another
service using HTTPS port 443. Use the exact `https://<machine>.<tailnet>.ts.net` URL
printed by Serve, without `:8000`. Substitute the local target port if you started
the app with a different `-Port`. Serve terminates TLS and proxies to loopback;
`--bg` persists its configuration across restarts but does not start Uvicorn.
The status must indicate tailnet-only access. See the
[Serve guide](https://tailscale.com/docs/features/tailscale-serve) and
[Windows command examples](https://tailscale.com/docs/reference/examples/serve).

**Administrator authentication stays enabled:** Remote operators still enter the
application's configured `ADMIN_USERNAME` and `ADMIN_PASSWORD` at the browser's
HTTP Basic prompt. Tailscale identity does not replace these credentials or grant
application administrator rights. Do not put credentials in URLs or share browser
sessions. `/health` and `/api/catalog/songs` retain their existing unauthenticated
application behavior, but the Serve URL is reachable only by permitted tailnet
clients. All other routes, including readiness and documentation, require Basic
authentication. No application changes are required.

**Verify from a remote computer:** Connect Tailscale and use a separate internet
connection (for example a hotspot), then open the printed HTTPS URL. Confirm a
valid certificate, a Basic challenge in a fresh/private browser session, and
successful authenticated `/api/readiness`. Opening `/health` should return only
the minimal health response. Without valid app credentials, admin URLs must fail;
from a tailnet device denied by policy, HTTPS access must fail. With Tailscale
disconnected and no alternate tailnet route, the private URL must be unreachable.
These checks are read-only; do not apply synchronization or corrections. If access
fails, check both clients' `tailscale status`, Serve status, DNS, access policy and
local app health. Never bypass certificate warnings or broaden access to diagnose.

**Disable remote access:** On the karaoke PC, in Administrator PowerShell:

```powershell
tailscale serve --bg --https=443 http://127.0.0.1:8000 off
tailscale serve status
```

Use the same target if you chose another local port. Confirm this route is absent
and remote HTTPS access fails while local loopback access still works. Closing
the setup terminal does not disable background Serve. For a particular operator,
remove their policy permission/device access instead, reviewing other grants that
could still permit access. Disconnecting Tailscale stops connectivity temporarily;
the persistent Serve configuration can resume on reconnection unless disabled.
See the [Serve CLI reference](https://tailscale.com/docs/reference/tailscale-cli/serve).

## Minimal requirements
- Python 3.11+
- See `requirements.txt` for packages to install (FastAPI, Uvicorn, SQLModel, etc.)

## Writer coordination

Synchronization, correction/metadata writes and visibility settings share the
project-root `.catalog-writer.lock` across processes. Lock order is the optional
nonblocking sync request guard, then this writer gate, then SQLite, then JSON
read/modify/replace. Nested correction saves reuse the gate. All worker processes
must share this lock file on a filesystem supporting OS file locks; do not delete
or replace it while workers are running. Exceptions release the lock, and the OS
releases it when a worker exits. SQLite/JSON crash recovery limitations remain.

## Configuration initialization and recovery

For a **new installation only**, explicitly create empty settings before import
or startup:

```powershell
python -m app.configuration init --confirm INITIALIZE
```

This creates missing `manual_corrections.json` and `catalog_visibility.json`
under the shared writer lock, using atomic, non-overwriting publication. Existing
valid files (including unrelated visibility fields) are preserved byte for byte;
existing invalid/unreadable files cause an error rather than a reset. Initialization
does not touch SQLite or XML. It requires a filesystem supporting hard links.

An existing empty JSON object is an intentional empty configuration (legacy
compatible); the initializer writes explicit empty folder/override collections.
Missing, unreadable or malformed visibility settings disable the public catalog;
settings APIs refuse to recreate them. Imports, synchronization and correction
writes require a valid corrections file, even when it contains no corrections.
Keep both JSON files protected and included in verified backups.

If configuration disappears on an existing installation, **do not initialize it
to bypass the error**: that would deliberately discard exclusions or correction
history. Stop all clients, fix access permissions if appropriate, then use the
verified offline backup/restore commands below to recover a set containing the
required files. Backups still preserve missing-file states for compatibility;
restoring such a set leaves dependent operations unavailable until configuration
is recovered. Verify restored settings before restarting public access. Normal
initialization failures remove newly published files; after a process interruption,
inspect both files before retrying.

## VirtualDJ XML snapshots

XML consumers share a stable snapshot reader: it compares file identity, size
and modification/change timestamps around two reads from one open handle. It
rejects observed writes, truncation and replacement, and validates XML before
returning immutable bytes. Synchronization hashes, parses and plans from those
same bytes; execution revalidates the preview under its writer/SQLite locks and
checks the source again before commit. Source failures roll back execution.

Publish complete exports to a temporary file on the same filesystem, flush/close
it, then atomically replace the configured `VIRTUALDJ_XML_PATH`. Avoid editing
the published file in place. Readers never modify the original XML. Source
writers do not share the application lock: a change after the final check cannot
be prevented, but execution still applies only the validated immutable snapshot.
Filesystem metadata checks are best effort (especially on network filesystems);
a stable, well-formed partial export cannot be distinguished reliably from an
intentionally smaller catalog without an external completion protocol. Missing
paths remain informational and are never automatically deleted or moved.

## Backup and recovery

`KARAOKE_DB_PATH` selects the SQLite file. Unset or empty uses project-root
`karaoke.db`; relative paths resolve against the project root, independent of the
working directory. Set it before starting any server, importer or maintenance
command; all processes must use the same setting. Create its parent directory
first when choosing a new location. For example:

```powershell
$env:KARAOKE_DB_PATH = 'C:\SalonTropicaData\karaoke.db'
python -m app.backup backup --directory 'D:\SalonTropicaBackups'
python -m app.backup verify 'D:\SalonTropicaBackups\<timestamp-id>'
```

Without `--directory`, backups go to project-root `backups/` (ignored by Git).
Each new, timestamped set contains a SQLite backup-API snapshot, byte-preserved
`manual_corrections.json` and `catalog_visibility.json`, and a checksum manifest.
Missing files are explicitly recorded and never created by backup. Integrity
checks cover SQLite structure/foreign keys, JSON validity and SHA-256 checksums.
Incomplete sets are retained for diagnosis and rejected by verification. Existing
sets are never reused. Store sets on protected storage, preferably a separate
disk with an additional off-machine copy; checksums detect damage, not tampering.
The VirtualDJ source XML and credentials are not included.

Backup holds the shared writer gate across SQLite and JSON reads, coordinating
with the application's synchronization, metadata and visibility writers. External
tools that bypass that gate must be stopped for a consistent multi-file snapshot.

For restoration, **stop all servers, importers, SQLite tools and other clients**.
Use the intended `KARAOKE_DB_PATH` setting; restoration targets that location and
the project-root JSON files, rather than the original paths in the manifest:

```powershell
python -m app.backup restore 'D:\SalonTropicaBackups\<timestamp-id>' --offline --confirm RESTORE --safety-directory 'D:\SalonTropicaBackups'
```

Both flags are required. The command rejects active SQLite transactions and
remaining SQLite WAL/SHM/journal files; idle clients cannot be detected, so the
operator must stop them too. Close/checkpoint clients normally; do not delete
SQLite sidecars to bypass this check. Input integrity is checked before any data
replacement. A separate safety set preserves current data, including missing
files, before restoration begins. A file marked missing in the selected set is
removed from the destination. Ordinary failures attempt to restore the previous
data and report the safety-set location; keep all sets until recovery is verified.

Multi-file restoration is not atomic across process crashes or power loss, and
rollback can itself fail if storage is unavailable. After an interruption, stop
all clients and restore the reported safety set (or another verified set). Corrupt
current data is preserved as a forensic safety copy marked invalid; it is not an
automatically restorable set. Resolve storage errors before retrying and inspect
the reported safety copy manually if necessary. Restart only after verification.

## Tests

Run from the project root:

```powershell
.\.venv\Scripts\python.exe -m pytest -q
Get-ChildItem tests/frontend/test_*.js | ForEach-Object {
    node $_.FullName
    if ($LASTEXITCODE -ne 0) { throw "Frontend test failed: $($_.Name)" }
}
```

Python tests live in `tests/backend/`; `pytest.ini` configures discovery and
project imports. Shared fixtures isolate correction and visibility settings in
temporary files. JavaScript tests live in `tests/frontend/` and use mocked APIs;
their dashboard paths resolve relative to the test files. Node.js is required
for these checks. Tests do not require the application server or live data.

## Recommended repository contents
- app/ (source)
- requirements.txt
- plan.txt
- README.md
- .gitignore (exclude .venv, karaoke.db, .env)

## Important notes
- Use SQLite for prototyping (single-file DB). Do not commit `karaoke.db`.
- Keep the original XML/JSON fragment in the DB (`original_blob`) so you can reprocess later.
- Trim and index only fields needed for the karaoke book (title, artist, duration, POIs, language, checksum).

## Example API endpoints (prototype)
- GET /songs?language=es&limit=50
- GET /songs/top?limit=10
- GET /songs/{id}
- POST /songs/{id}/adjust
- POST /import/scan
