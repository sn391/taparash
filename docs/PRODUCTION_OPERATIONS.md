# Production Operations Guide

This guide covers the minimum operational practices needed to run Taparash reliably in production.

## Scope

Use this guide when running:
- the FastAPI service via `taparash serve`
- the dashboard at `/dashboard`
- batch or scheduled filtering jobs
- deployments that rely on metrics, DLQ auditing, or optional connectors

It complements, but does not replace, the API and feature documentation in `/README.md`.

---

## 1. Deployment model

### Recommended baseline

- Run Taparash behind an internal reverse proxy or ingress.
- Bind the application to a private interface unless the service is intentionally exposed.
- Terminate TLS at the ingress or proxy layer.
- Treat the dashboard as an internal operations tool; the API token is a shared service credential and does not provide user or tenant identity.
- Prefer one process per container/pod and scale horizontally.

### Minimum install sets

Core API only:

```bash
pip install "taparash[api]"
```

The API extra installs FastAPI and Uvicorn. It does not install the optional `httpx` test-client dependency; add `httpx` only in environments running API integration tests.

API with metrics:

```bash
pip install "taparash[api,metrics]"
```

API with document connectors:

```bash
pip install "taparash[api,connectors]"
```

### Example start command

```bash
taparash serve --host 127.0.0.1 --port 8000
```

For container or orchestrated deployments, expose the service through the platform and avoid development-only `--reload`.

---

## 2. Runtime hardening checklist

Before promoting to production:

- Disable `--reload`.
- Set `TAPARASH_API_TOKEN` in the platform secret manager to a cryptographically random value of at least 32 characters; the API refuses to start without it.
- Keep the service on a private network or behind an authenticated ingress even with application bearer authentication enabled.
- Send `Authorization: Bearer <token>` on API requests. `/health` is the only unauthenticated HTTP route; WebSocket ingestion also requires bearer authentication.
- The bundled browser dashboard prompts for the token once per browser session and exchanges it for a signed short-lived HttpOnly, Secure, SameSite=Strict cookie; the API token itself is not stored in the cookie. HTTPS is required for browser session authentication; the cookie always has Secure enabled.
- Enforce request size limits at the reverse proxy.
- Apply rate limiting at the proxy or API gateway.
- Restrict cloud connector credentials to read-only access.
- Limit local file ingestion to approved roots only.
- Pin optional dependency versions in deployment environments.
- Configure repository branch protection/rulesets in GitHub (settings are outside the code repository): require pull requests and at least one approval, require the test matrix, code-quality/security and build/install checks to pass, dismiss stale approvals, and prevent bypass except for a documented break-glass process. Confirm the required status-check names match the current workflow jobs.
- Protect the `pypi` GitHub environment with required reviewers and restrict its deployment branches to release tags. Confirm PyPI trusted publishing is bound to this repository and workflow; avoid manual publish dispatch for production except an audited break-glass process.
- Store secrets in the platform secret manager, not in config files.
- Monitor disk growth for SQLite DLQ files and exported audit bundles. The DLQ stores rejection reason and timestamp only; it does not retain rejected text, free-form reason details, metadata, or text-derived measurements.
- When upgrading a database created by an older version, startup redacts existing rows in the active DLQ database. Separately purge old exports, backups, snapshots, and any retained SQLite WAL/journal copies according to your retention policy; this migration cannot sanitize copies outside the active database.

### Reverse proxy expectations

Your proxy or ingress should ideally enforce:
- TLS
- request body size limits
- request timeouts
- connection limits
- access logging
- authentication for dashboard exposure if public access is possible

---

## 3. Health and readiness

### Health endpoint

Taparash exposes `/health` and `/ready` from the FastAPI app created by `src/taparash/server.py`.

Use `/health` for liveness only; it confirms the process is responding. Use authenticated `/ready` for routing/readiness decisions. Readiness checks pipeline initialization and performs a bounded SQLite integrity/write-lock probe when DLQ is enabled. A 503 means keep the instance out of service. It does not verify cloud credentials or downstream application dependencies.

Recommended production policy:
- **Liveness**: process responds on the health route
- **Readiness**: `/ready` passes the pipeline and configured DLQ checks; separately verify optional dependencies for the selected deployment mode

### Startup validation

At deployment time, verify:
- the package imports successfully
- the configured optional extras are installed
- the API process starts cleanly
- the metrics endpoint responds when metrics are enabled
- disk paths for DLQ or exports are writable when used
- `/ready` returns 200 before adding the instance to service

---

## 4. Observability

### Metrics

If installed with `taparash[metrics]`, scrape `/metrics`.

Track at minimum:
- total processed chunks
- acceptance and rejection counts
- PII hit counts
- wall-clock processing time
- rejection reasons by category

### Logs

Capture:
- application stdout/stderr
- reverse proxy access logs
- deployment events
- dependency audit and CI security scan artifacts

### Suggested alerts

Create alerts for:
- sustained API unavailability
- sudden rejection-rate spikes
- sudden PII-hit spikes
- DLQ growth above expected thresholds
- repeated dependency audit failures
- repeated security scan failures in CI

---

## 5. Dead-letter queue (DLQ) operations

Taparash uses a SQLite-backed DLQ for rejected chunks when enabled.

### Operational expectations

- Place the DLQ database on persistent storage if audit retention matters.
- Back it up if it is part of your compliance trail.
- Rotate or archive exports on a schedule.
- Monitor file size growth.
- The current DLQ stores rejection reason and timestamp only; it intentionally does not retain rejected text or text-derived metadata.

### Retention guidance

On first startup with a database from an older version, Taparash scrubs existing text and text-derived fields from active rows. This operation cannot remove data in prior exports, backup snapshots, filesystem copies, or retained SQLite journals/WALs; purge those independently using the deployment's retention process. After taking a compliant backup and applying retention/deletion, an operator may call `DeadLetterQueue.purge_database_files()` to checkpoint/truncate the WAL and vacuum the active database. This is maintenance, not a substitute for purging backup/export copies; run it during a quiet window and ensure SQLite has exclusive access. Define and document:
- retention period
- export frequency
- access control policy
- deletion procedure
- incident response path if sensitive data is written unexpectedly

If long-term retention is unnecessary, disable DLQ where appropriate.

---

## 6. Scaling guidance

### Stateless vs stateful behavior

Taparash can scale read-heavy filtering workloads horizontally, but deduplication state matters:
- stateless checks scale easily
- deduplication behavior depends on shared in-process state
- distributed mode fans out stateless work, while dedup stays coordinated locally

### Practical guidance

- For strict dedup consistency, keep a stable worker boundary per dataset or batch.
- For API deployments, avoid assuming dedup state is shared across replicas.
- For large scheduled jobs, shard input explicitly and document dedup scope.
- Capacity-test semantic and connector-heavy workloads separately from core text-only workloads.

---

## 7. Cloud and local connector controls

The repository includes cloud ingestion helpers. Each load defaults to at most 1,000 objects, 50 MiB per object, 500 MiB aggregate transfer, and 100,000 records per object. Code enforces those hard ceilings even when callers request higher limits. Tune lower for expected workloads. These are application parsing/transfer bounds, not substitutes for cloud IAM, network egress policy, upstream timeouts, or capacity testing.

### Required controls

- use least-privilege credentials
- allow read-only access only
- scope bucket/container prefixes narrowly
- set object count and byte limits conservatively
- allow `file://` ingestion only for approved roots
- test failure behavior for oversized or malformed files before rollout

### Change-management requirement

Any deployment enabling cloud connectors should include:
- connector-specific integration tests
- credential rotation procedures
- explicit owner approval
- logging and monitoring for ingestion failures

---

## 8. Release readiness checklist

Before each release, retain evidence for each gate:

- CI test workflow passes on the supported Python and OS matrix; skipped optional-integration tests are reviewed and an installed-extras run covers the supported integrations.
- Code-quality, security scan, dependency audit, and package-build workflow runs are green; accepted findings have a named owner and tracked due date.
- The exact wheel from the build artifact is installed in a clean environment, imported outside the checkout, and exercised with a core pipeline and authenticated API smoke test.
- `twine check` passes; wheel and source archive contents are reviewed for expected modules, dashboard assets, and absence of secrets/test data.
- An authorized operator validates production settings: API token from the secret manager, TLS/reverse-proxy limits, health/readiness, metrics when enabled, writable storage if used, and rollback procedure.
- Required GitHub branch rules and PyPI environment protection/trusted-publisher configuration have been checked in repository settings; record the check date and approver because these controls cannot be proven by repository CI.
- Dashboard assets load correctly when shipped; operations and migration notes cover new endpoints, connectors, storage changes, and sensitive-data cleanup.

---

## 9. Incident response basics

Prepare a lightweight runbook for:
- API unavailable
- elevated rejection rate
- unexpected PII detections
- DLQ growth or corruption
- connector credential failure
- dependency vulnerability report

Each runbook should define:
- who responds
- where logs and metrics live
- rollback or disablement steps
- how to preserve evidence if compliance review is needed

---

## 10. What is still not covered automatically

This repository now has better CI and packaging validation, but production operation still requires environment-specific controls that code cannot enforce alone:

- network isolation
- TLS termination
- authorization policy beyond the shared API bearer token (for example, per-user roles or tenant isolation)
- secret storage and rotation
- backup and retention policies
- rate limiting and WAF controls
- deployment-specific health/readiness probes

Treat this guide as the minimum bar, then adapt it to your platform. The API bearer token is a shared service credential, not per-user identity or a complete authorization model; protect it with the platform secret manager and rotate it through controlled deployment.
