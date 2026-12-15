---
description: Trigger Runtime synchronization and inspect asynchronous operation and sync status
---

Use the authenticated host Runtime `/v1/*` API or corresponding `/mcp` tools:

1. Read `GET /v1/prompt`, `GET /v1/agent-config` and `GET /v1/sync/status`. Respect policy; do not trigger synchronization in readonly, paused or off mode.
2. Submit `POST /v1/sync/trigger` with the scoped Runtime client. HTTP 202 means accepted, not completed. Inspect the returned `operation_id` through `GET /v1/operations/{operationId}`; report pending work as pending.
3. Read `GET /v1/sync/status`, `GET /v1/status/light` and, if needed, `GET /v1/host/account`. Report only returned counts/account state; do not infer cloud totals.
4. Summarize accepted/completed/failed status and outstanding issues. Relay safe error codes without credentials or raw response bodies. Account and model setup belongs to host settings; the plugin does not start Runtime or change credentials.
