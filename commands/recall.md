---
description: Recall through Runtime /mcp or /v1, then read selected full bodies
---

Perform a read-only Respire Runtime recall:

1. If arguments are empty, ask what to recall. Otherwise use the project name and "$ARGUMENTS" in `POST /v1/memories/recall` with `{"query":"project + keywords","top_k":5}`, or the corresponding Runtime `/mcp` tool.
2. Inspect `hits[].score` and `hits[].memory`. Automatic injection contains titles only. Resolve short IDs through `GET /v1/memories/resolve?prefix=...`, then read `GET /v1/memories/{memoryId}`. Read a `superseded_by` successor first.
3. If hits are absent/off-topic, try different terms, synonyms or English equivalents before concluding no relevant record was found.
4. Briefly report relevant facts and short IDs, distinguish history from verified evidence, and keep credentials out of queries. Respect off/readonly policies; never switch mode or start Runtime to make retrieval succeed.
