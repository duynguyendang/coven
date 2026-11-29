# Coven Improve 2026-11-29 — Requirements

## R1. Durability and bounded memory

- R1.1 A batch of 500 events to `POST /v1/events` commits in exactly one SQLite transaction, and
  the in-memory read model never diverges from the database on rollback.
- R1.2 `SqlStore.hydrate()` streams rows in keyset-paginated batches and never allocates an array
  holding the whole `events` table.
- R1.3 A compact read-model snapshot lets a restart replay only events after its cursor.
- R1.4 Expired events are evicted from both storage and RAM while the server runs, on the Node
  cloud and on the Cloudflare Worker.

## R2. No leaked secrets or production addresses

- R2.1 No production IP or hostname is a default in public scripts or tests; scripts fail with
  setup instructions when their configuration is missing.
- R2.2 The admin token is entered in a masked dialog, kept only for the browser session, and
  removed from both the query string and the fragment of the URL.
- R2.3 Python and TypeScript redaction stay identical, including the new `github_pat_`,
  `sk-ant-`, `AIza` and scoped `Bearer` token formats, with no unreachable branches.

## R3. Reliable host, relay and HTTP/UI behaviour

- R3.1 Network git commands have hard timeouts and non-interactive auth; a stalled remote cannot
  hold a Host worker, and a `merge_check` from a git-tracked config is never trusted.
- R3.2 The relay reuses one `httpx.Client` across pushes and heartbeats, and its global caches
  are locked and capped.
- R3.3 Idempotent replays carry the full security headers; request size is measured in bytes;
  repeated auth failures are rate-limited on every deployment; SSE is not gzipped.
- R3.4 Re-authentication on the dashboard does not multiply background polling timers.

## R4. Maintainability and observability

- R4.1 Every host coordination module is under 800 lines, public imports remain compatible, and
  exceptions on critical paths are logged with task context.
- R4.2 CI uses a pinned Node image for Docker builds and runs static checks before tests.
- R4.3 A `read`-scoped `GET /v1/stats` endpoint reports event/run counts, SSE clients and, where
  the runtime supports it, heap and RSS; the contract documents it.
