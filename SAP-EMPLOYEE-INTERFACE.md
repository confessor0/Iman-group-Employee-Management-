# SAP ERP 6.0 EHP7 employee interface handoff

The application needs a read-only SAP Gateway OData V2 service over HTTPS. The SAP team should identify an existing approved service or expose a scoped `Z*` service. No endpoint name or SAP property in this document is asserted to exist in Iman Group's landscape.

## Required record

| Application field | Meaning | Required for dispatch |
|---|---|---|
| `id` | Stable SAP employee/personnel number | Yes |
| `name` | Employee display name | Yes |
| `designation` | Job title | No |
| `department` | Department | No |
| `project` | Project/site identifier | Required for project access scope |
| `status` | Employment status | Recommended |
| `email` | Official employee email | Yes |
| `manager_name` | Project manager | No |
| `manager_email` | Project manager CC email | Yes |

The SAP team must confirm the source of each value, including project-manager assignment and email, and whether inactive employees remain queryable. Only one current row per employee ID should be returned. The app rejects missing ID, name, employee email or manager email.

## Service contract to provide

- QA HTTPS service root, entity set, and `$metadata` document.
- SAP property names for all nine fields and a non-sensitive sample `d.results` response.
- Authentication mode: bearer or Basic over TLS, service user/role scope, SAP client if needed, and network access method.
- Server paging/`d.__next` format, expected counts, maximum page size, rate limits, and sync cadence.
- Timeouts, maintenance behavior, error examples, support owner, and transport/change number.

The adapter requests `$format=json`, `$top=200`, and `$select` for mapped properties. It follows OData V2 `d.__next` within the configured HTTPS service host. The SAP service must allow these query options. If its response differs, update and test the adapter against its real metadata and sample payload before connection.

The app never writes employee data to SAP. Correspondence and audit records remain in the app's archive. Additional SAP document writeback requires a separately approved interface and transaction contract.
