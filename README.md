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
