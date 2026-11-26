# Iman Group HR Legal Correspondence

Server-backed HR document issuance and archive for SAP ERP 6.0 EHP7 employee data. SAP remains the read-only employee source. The application owns its correspondence, attachments, audit events, and email dispatch records.

## Run locally

1. Install Python 3.11 or newer: `python -m pip install -r requirements.txt`.
2. Copy `.env.example` to `.env` and set a random `APP_SECRET` (24+ characters), `ADMIN_EMAIL`, and `ADMIN_PASSWORD` (12+ characters).
3. Run `python app.py` and open `http://127.0.0.1:8000`.
4. For local demonstration only, set `DEMO_MODE=true` before first start to load three `.invalid` sample employees. Sample addresses cannot be emailed.

The first start creates the administrator account. Back up `data/archive.db` and the entire `data/files/` directory together. Run behind HTTPS and set `COOKIE_SECURE=true` for a shared deployment. `DATA_DIR` sets the persistent storage root (the Docker image uses `/data`). Preserve `APP_SECRET` permanently: it signs sessions and audit records and encrypts saved integration settings.

## SAP ERP 6.0 EHP7

The adapter in `sap_adapter.py` consumes a confirmed **SAP Gateway OData V2** read service. It handles `d.results` and `d.__next` pagination, HTTPS, bearer or Basic authentication, optional SAP client, response size and page limits, and explicit field mapping. It does not infer a standard employee endpoint: SAP Gateway services and property names depend on installed components and Iman Group configuration.

An administrator can enter `SAP_ODATA_SERVICE_ROOT`, `SAP_ODATA_ENTITY_SET`, `SAP_ODATA_FIELD_MAP`, and either `SAP_API_TOKEN` or `SAP_USER`/`SAP_PASSWORD` in **Integrations**. The field map must contain all nine application fields. Secret values are encrypted in the database and masked in the UI. The administrator can run **Refresh employees** after saving. Sync upserts SAP records by employee ID; the UI does not edit them. The SAP team must provide a QA service URL, `$metadata`, entity set, property mapping, authentication, network route, paging behavior, and example response. See [the specific handoff](SAP-EMPLOYEE-INTERFACE.md).

## Correspondence workflow

1. Search the employee and review their archive and previous warnings.
2. Complete one of the preserved Word forms in `templates/source/`, export it to a final PDF, and upload that PDF as a new correspondence draft. The application stores the exact PDF bytes and SHA-256. A basic Latin-text letter generator is also available for other approved formats.
3. Add supporting files to the draft. An HR manager or administrator reviews and approves it. Approval freezes the document and attachments.
4. A manager or administrator submits the approved PDF and attachments through the configured SMTP account. The employee is the primary recipient and SAP's project manager email is copied. The status is **sent** after SMTP accepts the message, never automatically **delivered**.
5. A provider integration can submit signed delivery/bounce events to `POST /api/email-events`; see `EMAIL_EVENT_SECRET`. This is a generic ingestion contract, not a configured mail-provider webhook. Reconcile an interrupted `submitting` state against the provider before using the administrator resolution endpoint. A failed SMTP call may also have been accepted remotely; inspect the provider before retrying.
6. Download verifies the stored file hash and records an audit event. Historical uploads are labeled separately and are never shown as application-sent email.

Roles include super administrator, HR manager, HR executive, project management, and auditor/legal. Project management is restricted to assigned projects. The administrator can create and deactivate users, change their own password, add versioned DOCX templates, and enter SAP, SMTP, and signed delivery-event settings. A CSV correspondence report and audit-chain verification are available to authorized roles.

## Limits before live use

- The supplied Word forms are preserved and downloadable, but exact in-app Word rendering and Arabic text composition are not implemented. Use the approved-PDF route for these bilingual forms. Legal/HR must review each completed letter and its factual basis.
- SAP QA access, a company SMTP account, and the actual provider delivery-event mapping have not been supplied or tested. The adapter is implemented against an OData V2 contract and tested with synthetic responses.
- SQLite triggers block ordinary audit edits/deletes and HMAC chaining detects changes, but a host/database administrator can still alter storage. A legally durable installation needs immutable offsite copies, independent audit export, backup restore drills, retention policy, key custody, and security review.
- A Dockerfile and Railway configuration are included. Railway needs a dedicated project and persistent volume mounted at `/data`. Production sizing, monitoring, scheduled offsite backups, rate limiting, and identity-provider integration remain environment-specific work.

## Railway deployment

Use a separate Railway project for HR records. Configure `APP_SECRET`, `ADMIN_EMAIL`, `ADMIN_PASSWORD`, `COOKIE_SECURE=true`, and `DEMO_MODE=false` as service variables. Attach a persistent volume at `/data` before the first deploy; the Docker image already sets `DATA_DIR=/data`. Expose the service with a Railway domain and verify `/health`, then sign in as administrator and enter the SAP and mail details in **Integrations**. Do not enter real employee records or send legal correspondence until SAP QA, SMTP, delivery-event mapping, backup recovery, and HR/legal acceptance are complete.

## Verification

Run `python -m unittest discover -s tests -v`. Tests cover approved-PDF issuance, evidence, SMTP submission with a fake server, duplicate-send rejection, SAP OData pagination, signed delivery events, reporting, and audit verification. These are local tests, not live SAP or mail acceptance.
