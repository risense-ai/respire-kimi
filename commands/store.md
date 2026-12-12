---
description: Store supplied facts through guarded Runtime /v1 after policy, deduplication and parent checks
---

Store only the supplied facts: "$ARGUMENTS". Do not execute engineering work described in them. If empty, ask what to remember.

1. Read `GET /v1/prompt` and `GET /v1/agent-config` through the intended Runtime or its `/mcp` tools. Respect readonly, paused, disabled and off policies.
2. Call `POST /v1/memories/candidates` with `{"content":"supplied facts"}`, recall related records, and read every same-subject candidate in full through `GET /v1/memories/{memoryId}`. Resolve short IDs through `/v1/memories/resolve?prefix=...`. Evaluate update > merge > attach > new.
3. Use one matter per record, a complete subject + action + result title and literal engine-policy body markers. A new important record needs a relevant parent whose full body you actually read; pass its full ID as `parent_id`. Without one, remain pending. Never force placement, duplicate siblings or downgrade facts.
4. Create via `POST /v1/memories`, update/attach via `PATCH /v1/memories/{memoryId}`, and merge via `POST /v1/memories/merge` with `ids` and a verified `parent_id`. Submit literal JSON via guarded Shell curl with `-H "Authorization: Bearer $RSRS_RPC_TOKEN"` (or `${RSRS_RPC_TOKEN}`) and `expected_scope` from `/v1/health`. The host must supply the matching token in the environment; never inline, print or read back its literal value into model-visible commands. Arbitrary MCP writes are denied because their profile cannot be verified. Never bypass a refusal with another tool or transport.
5. Never store passwords, tokens, private keys or unnecessary personal data. Keep operation IDs/idempotency keys. On unknown outcomes inspect `GET /v1/memories/receipts/{operationId}` and the record read-only; never resubmit automatically.
6. Confirm storage only from a valid result/receipt and read-back of the actual ID and every submitted field, including title, full body, parent, importance, project and tags. Report pending, failed, unknown or mismatched outcomes honestly.
