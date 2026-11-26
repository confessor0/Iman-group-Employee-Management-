# SAP ERP 6.0 EHP7 API Integration Guide

## Purpose

This document defines how Iman Group can expose SAP ERP 6.0 EHP7 data and business operations to our application, and what we need from Iman Group to consume those APIs safely.

The preferred integration is an SAP NetWeaver Gateway OData service over HTTPS. Existing SAP standard services should be used where they meet the requirement. If no suitable standard service exists, Iman Group should create a customer-namespaced (`Z*`) service or a small integration facade over approved BAPIs/function modules.

The exact service names and fields must be confirmed against Iman Group's SAP release, support-package level, installed components, and business process configuration.

## 1. Integration options

| Option | Best use | Recommendation |
|---|---|---|
| OData V2 through SAP Gateway | Application reads, searches, creates, updates, and invokes SAP business operations | **Preferred** for this application |
| SOAP web service | Existing enterprise service, structured synchronous operation, or a service already governed by SOA Manager | Acceptable where OData is unavailable |
| RFC/BAPI | Internal SAP-to-SAP or controlled middleware integration | Use behind an API facade; do not expose RFC directly to the internet |
| IDoc | Asynchronous, batch, or event-style exchange | Use for outbound/inbound documents where asynchronous processing is appropriate |
| Direct database access | Reporting-only scenarios | Not recommended for transactional integration |

### Recommended architecture

`Our application -> HTTPS/API gateway or VPN -> SAP Gateway -> OData service -> SAP ERP 6.0 EHP7`

For an operation that requires an existing BAPI or custom ABAP logic:

`Our application -> OData facade -> approved BAPI/function module -> SAP business object`

This keeps SAP validation, authorization, commit/rollback behavior, and audit logic inside SAP rather than duplicating it in the application.

## 2. Information we must first provide to Iman Group

Before development, send Iman Group a signed-off interface list. For each interface include:

1. Business purpose and business owner.
2. Direction: SAP to application, application to SAP, or bidirectional.
3. Trigger: user action, scheduled polling, or event/document creation.
4. Objects and fields required, including SAP technical names if known.
5. Read/write rules and business validations.
6. Expected volume, peak rate, pagination size, and latency target.
7. Whether the operation must be synchronous or can be asynchronous.
8. Error behavior and retry rules.
9. Test data and acceptance examples.

Example interface register:

| ID | Business operation | Direction | Method | Read/write | Priority |
|---|---|---|---|---|---|
| SAP-001 | Read business partners/customers | SAP -> app | OData GET | Read | High |
| SAP-002 | Read material/item master | SAP -> app | OData GET | Read | High |
| SAP-003 | Create or update application transaction in SAP | App -> SAP | OData POST/PATCH or SOAP | Write | High |
| SAP-004 | Receive SAP document/status update | SAP -> app | IDoc, webhook facade, or polling | Read/event | Medium |

The table above is a template, not a list of confirmed SAP services.

## 3. How Iman Group obtains or creates the APIs

### Step A — Confirm the SAP landscape

Iman Group's SAP Basis/ABAP team should confirm:

- SAP ERP release: ERP 6.0, Enhancement Package 7.
- SAP_BASIS and SAP_GWFND versions and support-package levels.
- Whether Gateway is embedded in the ERP system or deployed on a separate Gateway hub.
- HTTPS endpoint host, port, virtual host, and certificate chain.
- Available standard services relevant to the requested business objects.
- Whether a middleware/API gateway is mandatory under Iman Group security policy.

### Step B — Search for an existing standard service

The SAP team should check the installed Gateway service catalog and application documentation first. Standard services are preferable because they have SAP-defined metadata and business logic.

For an OData service, the SAP Gateway administrator registers and activates it using transaction `/IWFND/MAINT_SERVICE` on the Gateway system. SAP's documented activation flow includes selecting the system alias, adding the external service, assigning it to a package, activating the ICF node, and saving the service. The team should also verify the corresponding ICF node in transaction `SICF`.

### Step C — Create a custom OData service when no standard service fits

The ABAP team should:

1. Define a customer namespace, for example `ZIMAN_*`.
2. Define only the entities and fields required by the approved interface contract.
3. Implement the service using the Gateway OData framework available in the installed SAP version (commonly OData V2 on ERP 6.0 EHP7).
4. Read and validate data through approved SAP APIs, BAPIs, function modules, or business object logic.
5. Implement authorization checks for every read and write operation.
6. Implement server-side validation, transactional commit/rollback, and clear error messages.
7. Support `$filter`, `$select`, `$orderby`, `$top`, `$skip`, and server-side paging where applicable.
8. Avoid exposing unrestricted table reads or sensitive fields.
9. Register and activate the service in `/IWFND/MAINT_SERVICE` and activate its ICF node in `SICF`.
10. Transport the service through the normal development, quality, and production landscape.

If the business operation already exists as a BAPI or function module, Iman Group should expose it through a controlled service/facade rather than giving the application direct RFC credentials.

### Step D — SOAP or IDoc alternative

If Iman Group's architecture requires SOAP, the team should publish the approved service through SAP's web-service configuration, provide the WSDL, and specify the binding, authentication, certificates, and fault contract.

If the exchange is asynchronous, the team should use an IDoc or approved middleware flow and provide the message type, basic type/extension, segment definitions, partner profile expectations, status handling, and reprocessing procedure.

## 4. Security and connectivity requirements

Iman Group should provide a non-production endpoint first. Production access must be separately approved.

Minimum requirements:

- HTTPS/TLS only; no plain HTTP.
- Network path documented: VPN, private link, allow-listed IPs, or approved API gateway.
- A dedicated technical integration user, not a named employee account.
- Least-privilege SAP roles restricted to the required services and business objects.
- Separate credentials and, preferably, separate client/system users for development, QA, and production.
- Credential exchange through an approved secret-management process; never send passwords in ordinary email or source code.
- Mutual TLS, OAuth 2.0, or another approved mechanism where supported by the Gateway/API gateway. If Basic Authentication is used, it must be restricted to TLS and approved by security.
- Request correlation ID, timestamp, caller identity, and SAP application log reference in troubleshooting records.
- Rate limits, timeout limits, payload-size limits, and monitoring ownership.
- Data classification and masking rules for personal, financial, payroll, or other sensitive data.

## 5. API handoff package Iman Group must share

For every API, Iman Group should provide:

### Endpoint and environment

- Environment name: DEV, QA, UAT, or PROD.
- Base URL and service root.
- DNS/port and required network route or allow-list entries.
- TLS certificate requirements and certificate chain.
- SAP client/mandant, if relevant.
- Gateway hub versus embedded deployment.

### Contract

- OData service name and version, or SOAP service name and WSDL, or IDoc message details.
- Service metadata URL, for example `<service-root>/$metadata` for OData V2.
- Entity sets, keys, relationships, field definitions, data types, lengths, and mandatory fields.
- Supported HTTP methods and example requests/responses.
- Pagination, filtering, sorting, date/time, currency, unit, and timezone rules.
- Create/update semantics, idempotency rule, and duplicate-detection behavior.
- Maximum payload, page size, and rate limits.

### Authentication and authorization

- Authentication method and header requirements.
- Credential/certificate provisioning procedure.
- SAP technical user and assigned role description, without sharing secrets in the document.
- Required authorizations and the business data scope.

### Errors and operations

- HTTP/SAP error mapping and example error payloads.
- Retryable versus non-retryable errors.
- SAP transaction ID, application-log transaction, or correlation-ID lookup method.
- Monitoring, alerting, support contact, and support hours.
- Planned maintenance and change-notification process.

### Evidence

- Successful Postman/cURL or automated test collection against QA.
- Sample request and response with non-sensitive data.
- `$metadata` or WSDL file.
- Transport/change number and deployment date.
- Authorization test proving that unauthorized data is rejected.
- Test result covering success, validation failure, duplicate request, timeout, and SAP downtime.

## 6. Example OData handoff format

```text
Service name: ZIMAN_CUSTOMER_SRV
Version: OData V2
Environment: QA
Service root: https://<gateway-host>/sap/opu/odata/sap/ZIMAN_CUSTOMER_SRV/
Metadata:   https://<gateway-host>/sap/opu/odata/sap/ZIMAN_CUSTOMER_SRV/$metadata
Entity set: CustomerSet
Supported methods: GET, POST, PATCH (confirm exact behavior)
Authentication: <approved method>
Page size: 100
Timeout: 30 seconds
Correlation header: X-Correlation-ID
Support owner: <team/contact>
```

Example read request:

```http
GET /sap/opu/odata/sap/ZIMAN_CUSTOMER_SRV/CustomerSet?$select=CustomerId,Name,Status&$top=100&$skip=0 HTTP/1.1
Host: <gateway-host>
Accept: application/json
X-Correlation-ID: <generated-id>
Authorization: <approved-authentication>
```

Iman Group must confirm the real service root, entity names, fields, authentication headers, and whether the service requires an SAP CSRF token for state-changing requests. The application should obtain and send the token according to the service's configuration rather than assuming one fixed behavior.

## 7. Application-side implementation rules

Our application should:

- Keep SAP credentials and certificates in a secret manager.
- Use environment-specific configuration; never hard-code QA or production URLs.
- Use connection and request timeouts, bounded retries with backoff, and a circuit breaker for SAP outages.
- Send a unique correlation/idempotency key for every write where the contract supports it.
- Treat non-idempotent writes carefully: do not blindly retry after an unknown timeout.
- Validate response schema and required identifiers.
- Log correlation IDs and sanitized request/response metadata, not passwords or sensitive payloads.
- Handle SAP pagination and continuation until the complete result is retrieved.
- Record SAP document numbers/statuses returned by successful writes.
- Provide an admin-visible integration status and retry/reconciliation workflow where business-critical data is exchanged.

## 8. Acceptance test checklist

The integration is ready for production consideration only after both teams sign off the following:

- [ ] QA endpoint is reachable from the application environment.
- [ ] TLS certificate and hostname validation succeed.
- [ ] Authentication succeeds with the dedicated technical user.
- [ ] Authorized read returns only the approved data scope.
- [ ] Unauthorized object/company code/plant/business area access is rejected.
- [ ] Required filters, pagination, sorting, dates, currencies, and units are correct.
- [ ] Valid create/update produces the expected SAP document or business result.
- [ ] Invalid business data returns a useful, mapped error and creates no partial transaction.
- [ ] Duplicate request behavior is understood and safe.
- [ ] SAP timeout, 4xx/5xx, maintenance, and temporary network failure behaviors are tested.
- [ ] Monitoring and support contacts are confirmed.
- [ ] Production endpoint, credentials, roles, firewall rules, and transport are separately approved.
- [ ] A rollback and reconciliation procedure exists.

## 9. Request to send to Iman Group

> Please provide the SAP ERP 6.0 EHP7 integration API package for the approved interface list. For each interface, please confirm whether a standard OData/SOAP/IDoc service already exists. If not, please create a customer-namespaced service through the approved SAP development and transport process. Please provide the QA endpoint, service metadata/WSDL, API contract, field mapping, supported methods, authentication and network prerequisites, technical-user/role requirements, error and retry rules, sample requests/responses, test evidence, monitoring/support owner, and the change/transport number. Production access will be requested only after QA acceptance and security approval.

## 10. SAP references

- SAP Help: [Configuring OData Services](https://help.sap.com/docs/SAP_NETWEAVER_AS_ABAP_FOR_SOH_740/7259d88d94bb48c7b80b7928b7977ac6/08b0a4f2c99f4051bbe170dc011cad42.html?locale=en-US&state=PRODUCTION&version=7.40.17) — registration and activation through `/IWFND/MAINT_SERVICE`, including ICF-node activation.
- SAP Help: [Enabling OAuth 2.0 Authentication for OData Services](https://help.sap.com/docs/SAP_NETWEAVER_AS_ABAP_FOR_SOH_740/68bf513362174d54b58cddec28794093/1ec60c33be784846aad62716b4a1df39.html) — Gateway OAuth considerations for NetWeaver 7.40.

These references describe SAP Gateway procedures; they do not identify Iman Group's actual services. The service catalog, installed support packages, and Iman Group's security policy remain authoritative.

