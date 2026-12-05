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
