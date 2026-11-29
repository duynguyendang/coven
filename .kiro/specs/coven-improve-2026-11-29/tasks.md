# Implementation Plan: Coven Improve — 2026-11-29

## Overview

Twelve tasks to close the security, memory, HTTP/UI, maintainability and CI findings from the
2026-11-25/26 audit. Baseline: repo HEAD `30fc1fe` (2026-11-28). Each task declares the paths it
may write with `_Paths:_` and the command that checks it with `_Verify:_`. Run `make verify` at
the end of every phase.

**Execution order (shared paths):** `1 → 5 → 6` (`sqlstore.ts`), `2`, `3 → 9` (`web/index.html`),
`4 → 10` (`host.py`), `7`, `8 → 11` (`handler.ts`), `12`. Tasks in different groups may run in
parallel; tasks inside a group run in number order.

## Phase 1 — Security and I/O hotfixes (Critical)

- [x] 1. Batch transaction and cached statements for SQLite ingest (C2)
  - Goal: one `fsync` per `POST /v1/events` batch instead of up to 500, with `PRAGMA synchronous = FULL`.
  - Context: `server/src/sqlite.ts` sets `synchronous = FULL`; `SqlStore.ingest()` runs one
    `INSERT OR IGNORE` per event with no transaction and calls `db.prepare()` every time.
  - Change: (1) add optional `transaction?<T>(fn: () => T): T` to the `Sql` interface in
    `sqlstore.ts`; (2) in `sqlite.ts`, cache statements in `Map<string, StatementSync>` and
    implement `transaction()` with `BEGIN IMMEDIATE` / `COMMIT` and `ROLLBACK` on error;
    (3) wrap the ingest loop in `this.sql.transaction`, falling back to a direct loop when the
    adapter has no `transaction` (Cloudflare Durable Object compatibility); (4) test rollback on
    a mid-batch failure and 500-event idempotency.
  - Correction to the original plan: `this.record()` mutates the in-memory read model inside the
    loop. Defer `record()` calls until after a successful `COMMIT` (or re-apply them after a
    rollback), otherwise a failed batch leaves RAM ahead of the database.
  - Acceptance: 500 events commit in one SQLite transaction; statements are reused; all
    `sqlstore.test.ts` tests and the Worker typecheck pass.
  - Out of scope: the `events` schema and the snapshot work in Task 5/6.
  - _Agent: green-witch_
  - _Paths: `server/src/sqlite.ts`, `server/src/sqlstore.ts`, `server/test/sqlstore.test.ts`_
  - _Verify: `cd server && npm run check && node --test test/sqlstore.test.ts && cd worker && npm run check`_
  - _Requirements: 1.1_

- [x] 2. Remove hardcoded production IP from public scripts and tests (C3a)
  - Goal: no production address (`52.220.6.189` / `52-220-6-189.sslip.io`) as a default in public files.
  - Context: `scripts/deploy-lightsail.sh:11,14` and `run-host.sh:66` hardcode the real host and
    URL; the latter also defaults to `--token dev`.
  - Change: (1) require `COVEN_DEPLOY_HOST` and `COVEN_DEPLOY_URL` (or read `.env.deploy`, added
    to `.gitignore`) in `scripts/deploy-lightsail.sh`, with a clear error when missing; (2) drop
    the fallback URL and `--token dev` in `run-host.sh` — use `COVEN_CLOUD_URL` or a saved login
    only, and tell the operator to run `coven login` when both are empty; (3) update
    `tests/test_run_host_py.py` to use `https://coven.example.invalid`.
  - Acceptance: `grep -rn "52\.220\.6\.189"` returns nothing under `scripts/`, `run-host.sh` and
    `tests/`; running either script without its variables exits non-zero with setup instructions.
  - Out of scope: historical documents in `docs/plan/`.
  - _Agent: green-witch_
  - _Paths: `scripts/deploy-lightsail.sh`, `run-host.sh`, `.gitignore`, `tests/test_run_host_py.py`_
  - _Verify: `PYTHONPATH=src python3 -m pytest -q tests/test_run_host_py.py`_
  - _Requirements: 2.1_

- [x] 3. Replace `window.prompt()` for the admin token with a password `<dialog>` and strip `?token=` (C3b)
  - Goal: never show `COVEN_ADMIN_TOKEN` in clear text, never persist it past the tab, and remove
    `?token=` from browser history.
  - Context: `web/index.html:1101` uses `window.prompt()` and `localStorage.coven_admin`;
    `tokenFromUrl()` at 1071–1074 removes only `#token=`.
  - Change: (1) add `<dialog id="admin-dialog">` with `<input type="password" autocomplete="off">`
    instead of `window.prompt()`; (2) store `coven_admin` in `sessionStorage`, not `localStorage`;
    (3) make `tokenFromUrl()` remove the `token` query parameter with `history.replaceState`;
    (4) update the jsdom tests.
  - Acceptance: an admin action opens a modal with a password input and never calls
    `window.prompt()`; `coven_admin` is absent from `localStorage`; visiting `/?token=abc` clears
    `token` from `location.search`.
  - Out of scope: the server-side Bearer auth model; splitting `web/index.html` (NFR-MNT3).
  - _Agent: green-witch_
  - _Paths: `web/index.html`, `server/test/web.test.ts`_
  - _Verify: `cd server && node --test test/web.test.ts`_
  - _Requirements: 2.2_

- [x] 4. Mandatory timeouts on network git commands and lock down `merge_check` provenance (C4)
  - Goal: never hang a Host worker on a stalled remote, and never execute a `merge_check` read
    from a committed `.coven/config.json` in a foreign repository.
  - Context: network `git` calls in `src/coven/host.py` (275, 1296, 1316–1327, 2544–2545,
    2668, 2715–2741, 3242, 3939) and `src/coven/work.py` have no `timeout=`. `work.py:43`
    already has a `_git(root, *args, check=True)` helper — extend it rather than adding a
    second `run_git` with the same job.
  - Change: (1) extend `_git` with `timeout: int = 60`, `GIT_TERMINAL_PROMPT=0` and
    `GIT_SSH_COMMAND` containing `BatchMode=yes` + `ConnectTimeout=15`; (2) route the network
    calls in `host.py` (fetch/push/ls-remote) through it with `timeout=120` and handle
    `subprocess.TimeoutExpired` cleanly so the worker slot is released; (3) in `merge_into_base()`,
    reject a `merge_check` from a git-tracked `.coven/config.json` unless `COVEN_MERGE_CHECK`
    came from the environment, with an explicit message; (4) unit-test a simulated timeout and a
    git-tracked config.
  - Acceptance: a timed-out network git command fails cleanly and frees the worker; a repo with
    a tracked `.coven/config.json` cannot run its shell `merge_check` implicitly.
  - Out of scope: the `_Verify:` mechanism in `src/coven/verify.py`.
  - _Agent: green-witch_
  - _Paths: `src/coven/work.py`, `src/coven/host.py`, `tests/test_work.py`, `tests/test_auto_merge.py`, `tests/test_host.py`_
  - _Verify: `PYTHONPATH=src python3 -m pytest -q tests/test_work.py tests/test_auto_merge.py tests/test_host.py`_
  - _Requirements: 3.1_

## Phase 2 — Memory and cloud startup stability (Critical)

- [x] 5. SQLite index and keyset pagination for `SqlStore.hydrate()` (C1a)
  - Goal: remove the 2–3× RAM spike at startup and the full-table scan in time ordering / TTL.
  - Context: `server/src/sqlstore.ts:114–123` loads the whole `events` table into a JS array
    before sorting (OOM at 475 MB on a 1 GB Lightsail VM, 2026-11-25).
  - Change: (1) add `CREATE INDEX IF NOT EXISTS idx_events_order ON events(ts, run_id, seq, event_id)`
    to `SCHEMA`; (2) rewrite `hydrate()` to read 2,000-row batches with keyset pagination
    `WHERE (ts, run_id, seq, event_id) > (?, ?, ?, ?) ORDER BY ts, run_id, seq, event_id LIMIT 2000`
    and call `this.record()` per row without ever building a full `events[]`; (3) test that replay
    order is unchanged when several runs share a `ts`.
  - Note: the old in-memory sort tie-broke only on `ts`, `run_id`, `seq`; adding `event_id` makes
    exact ties deterministic. The test must pin this behaviour explicitly.
  - Acceptance: no full-event array in RAM; `EXPLAIN QUERY PLAN` uses `idx_events_order` for both
    hydrate and `DELETE FROM events WHERE ts < ?`.
  - Out of scope: read-model snapshots (Task 6).
  - _Agent: green-witch_
  - _Paths: `server/src/sqlstore.ts`, `server/test/sqlstore.test.ts`_
  - _Verify: `cd server && npm run check && node --test test/sqlstore.test.ts`_
  - _Requirements: 1.2_

- [x] 6. Read-model snapshot and runtime TTL eviction for `SqlStore` / `MemoryStore` (C1b)
  - Goal: restart of 60,000 events from ~2 min to under 10 s; stop unbounded RAM growth on a
    long-running server.
  - Context: `ttlDays` only runs at startup; `MemoryStore.events` grows without bound.
  - Change: (1) store a compact `snapshot:v1` in the `state` table with the latest event cursor
    and the aggregate state of `runs`, `projects`, `councils` and `board`; (2) write it every
    1,000 new events and on `SIGTERM` before exit; (3) on `hydrate()`, load the snapshot when
    valid and replay only events after the cursor; (4) add `pruneExpired()` on a 1-hour interval
    (with `unref()`) in `server/src/main.ts` to delete events older than `COVEN_TTL_DAYS` from
    SQLite and from `this.events`; (5) parity test: snapshot + delta equals full replay.
  - Corrections to the original plan: (a) `hydrate()` already loops over every `state` row for
    `dismissed:` / `idem:` / `lease:` keys — add an explicit branch that skips `snapshot:v1`;
    (b) `main.ts` does not run on Cloudflare Workers, so the Durable Object in
    `server/worker/index.ts` needs its own periodic eviction (alarm, or a call from
    `hydrate()`/`ingest()`), otherwise the leak remains on that deployment; (c) the snapshot
    must not include `idem:` rows (they have their own `state` keys and TTL).
  - Acceptance: restart with 10,000 old events + 50 new replays only 50; memory stabilises after
    `pruneExpired()`; `COVEN_NODE_OPTIONS` in `infra/lightsail/docker-compose.yml` can be lowered
    to a safe, swap-independent value.
  - Out of scope: DynamoDB store (`server/src/dynamo.ts`).
  - _Agent: green-witch_
  - _Paths: `server/src/sqlstore.ts`, `server/src/store.ts`, `server/src/main.ts`, `server/worker/index.ts`, `infra/lightsail/docker-compose.yml`, `server/test/sqlstore.test.ts`, `server/test/board.test.ts`, `server/test/main.test.ts`_
  - _Verify: `cd server && npm run check && node --test test/sqlstore.test.ts test/board.test.ts test/main.test.ts && cd worker && npm run check`_
  - _Requirements: 1.3, 1.4_

## Phase 3 — Relay and HTTP/UI hardening (Major)

- [x] 7. Shared `httpx.Client` pool and globally bounded state in `relay.py` (M2)
  - Goal: reuse Keep-Alive/TLS connections between pushes and heartbeats; make the global
    caches thread-safe and size-bounded for `relay up --machine`.
  - Context: `src/coven/relay.py:203,267` call `httpx.post()` per message; `_TASKS` (82) and
    `_PROGRESS` (83) are unsynchronised, unbounded dicts.
  - Change: (1) create one `httpx.Client(timeout=10.0, limits=httpx.Limits(max_keepalive_connections=10, max_connections=20))`
    in `_pump()`, pass it to `_push()` / `_heartbeat()` and close it in `finally`; (2) put
    `_TASKS` and `_PROGRESS` behind a `threading.Lock` with a 1,000-entry FIFO/LRU cap;
    (3) keep existing `httpx` mocks working.
  - Acceptance: consecutive batches and heartbeats share one client; caches never exceed the
    cap after >1,000 `run_id`s; `test_relay.py` and `test_machine_relay.py` pass.
  - Out of scope: the Unix socket frame protocol.
  - _Agent: green-witch_
  - _Paths: `src/coven/relay.py`, `tests/test_relay.py`, `tests/test_machine_relay.py`_
  - _Verify: `PYTHONPATH=src python3 -m pytest -q tests/test_relay.py tests/test_machine_relay.py`_
  - _Requirements: 3.2_

- [x] 8. Security headers on idempotent replay, no gzip on SSE, auth rate limit (M3a)
  - Goal: close the remaining HTTP gaps on the API and reverse proxy.
  - Context: `server/src/handler.ts:683,688` uses `text.length` instead of `byteLength(text)`
    and omits `SECURITY_HEADERS` + `Cache-Control: no-store` on replay; `infra/lightsail/Caddyfile`
    applies `encode gzip` to every route including `/v1/stream`; no brute-force cap on 401/403.
  - Change: (1) in `idempotent()`, use `byteLength(text) > MAX_BODY_BYTES` and attach
    `...SECURITY_HEADERS, "Cache-Control": "no-store"` to the replay response; (2) add a
    per-source-IP sliding-window counter for 401/403 (e.g. >20/minute returns `429` with
    `Retry-After`) in `server/src/app.ts`; (3) split a Caddy matcher so `/v1/stream` is not gzipped,
    and add `Strict-Transport-Security`.
  - Corrections to the original plan: the rate limiter in `app.ts` covers only the Node server —
    apply the same counter in `server/worker/index.ts` (or in the shared handler) so the Worker is
    not unprotected; behind Caddy the source IP must come from `X-Forwarded-For`, not a raw
    socket address.
  - Acceptance: `idempotent-replayed: true` responses still carry `X-Content-Type-Options`,
    `Referrer-Policy` and `Cache-Control: no-store`; repeated bad tokens return 429; SSE is not
    gzipped by Caddy.
  - Out of scope: OAuth/OIDC.
  - _Agent: green-witch_
  - _Paths: `server/src/handler.ts`, `server/src/app.ts`, `server/worker/index.ts`, `infra/lightsail/Caddyfile`, `server/test/idempotency.test.ts`, `server/test/api.test.ts`_
  - _Verify: `cd server && npm run check && node --test test/idempotency.test.ts test/api.test.ts`_
  - _Requirements: 3.3_

- [x] 9. Stop `setInterval` leaks on dashboard re-login (M3b)
  - Goal: calling `start()` again after session expiry/401 must not multiply background polls.
  - Context: `web/index.html:3437` `start()` installs two timers at 3447 and 3449 without
    clearing old handles. The third timer at 3459 (age labels) is outside `start()` and is not a leak.
  - Change: (1) store `fleetTimer` and `chatTimer` in `state`; (2) `clearInterval` both at the
    top of `start()` before registering new ones; (3) jsdom test: two logins leave exactly one
    active timer set.
  - Acceptance: repeated `start()` does not increase the rate of `GET /v1/projects` or
    `GET /v1/chat`.
  - Out of scope: `IN REVIEW` UI or CSS refactors.
  - _Agent: green-witch_
  - _Paths: `web/index.html`, `server/test/web.test.ts`_
  - _Verify: `cd server && node --test test/web.test.ts`_
  - _Requirements: 3.4_

## Phase 4 — God-module decomposition and structured logging (Major)

- [x] 10. Split `src/coven/host.py` (4,117 LOC) into a package and log swallowed exceptions (M1)
  - Goal: every coordination module under 800 lines, with logged context instead of silent
    `except Exception` blocks.
  - Context: `host.py` has **198** `def` definitions and **50** `except Exception` sites;
    class `Host` alone is 1,014 lines.
  - Change: (1) replace the module with package `src/coven/host/`: `prompts.py`
    (triage/job/plan prompt builders), `git_ops.py` (worktree, `merge_into_base`,
    `prune_branches`), `runner.py` (`run_agent`, `run_cloud_agent`, `execute`), `reviews.py`
    (`settle_reviews`, `ask_reviews`, `execute_plan`), `coordinator.py` (class `Host`,
    `reconcile_start`) and `__init__.py` re-exporting every public symbol for 100% backwards
    compatibility; (2) replace silent `except Exception` blocks on critical paths with
    `logging.getLogger("coven.host").warning(...)` including `task_ref` and the error type;
    (3) update the path in `AGENTS.md` and any doc list the harness checks.
  - Critical correction: `tests/test_harness.py::test_agents_md_points_at_things_that_exist`
    requires every path named in `AGENTS.md` to exist. `AGENTS.md` currently names
    `src/coven/host.py`, so the table row must change to `src/coven/host/` in the same commit or
    `make verify` fails. The previous `_Paths:` list omitted `AGENTS.md`.
  - Acceptance: no file in `src/coven/host/` exceeds 800 lines; no empty silent
    `except Exception:` on a critical path; full `make verify` (including `test_harness.py`)
    passes without changing the public API.
  - Out of scope: Chair lease behaviour or dispatch algorithm.
  - _Agent: green-witch_
  - _Paths: `src/coven/host/`, `src/coven/host.py`, `AGENTS.md`, `docs/ADD.md`, `tests/test_host.py`, `tests/test_harness.py`_
  - _Verify: `make verify`_
  - _Requirements: 4.1_

## Phase 5 — CI, observability and source hygiene (Minor)

- [x] 11. Pin the Docker base image, add CI linters and expose `/v1/stats` (N1, N2)
  - Goal: reproducible builds, early static checks, and memory/DB pressure metrics before an OOM.
  - Context: `Dockerfile:3` uses the floating `node:22-slim`; `.github/workflows/ci.yml` has no
    Python/TS linter; `/healthz` says nothing about heap or DB size.
  - Change: (1) pin `FROM node:22.18-slim`; (2) add `ruff` to `[project.optional-dependencies] dev`
    in `pyproject.toml` and add `ruff check src tests` plus
    `npm audit --omit=dev --audit-level=high` to `.github/workflows/ci.yml`; (3) add
    `GET /v1/stats` (scope `read`) in `handler.ts` returning `events_count`, `runs_count`,
    `sse_clients`, `heap_used_mb`, `rss_mb`; (4) update `docs/ADD.md` §6 (contract), the status in
    `docs/requirements.md`, and `infra/README.md` (restore runbook for `backup-last-deploy.db`).
  - Corrections to the original plan: `/v1/stats` is a new contract endpoint — `docs/ADD.md` §6
    must list it in the same change (harness rule), and `docs/requirements.md` must record the
    new requirement status; on Cloudflare Workers there is no `process.memoryUsage()`, so
    `heap_used_mb` / `rss_mb` must be `null` (or omitted) there rather than crashing.
  - Acceptance: `ruff check` is clean in CI; `/v1/stats` returns the schema with a `read` token
    and 401 without one; `Dockerfile` pins `22.18-slim`.
  - Out of scope: external Prometheus/Grafana integration.
  - _Agent: green-witch_
  - _Paths: `Dockerfile`, `.github/workflows/ci.yml`, `pyproject.toml`, `server/src/handler.ts`, `docs/ADD.md`, `docs/requirements.md`, `infra/README.md`, `server/test/api.test.ts`_
  - _Verify: `cd server && npm run check && node --test test/api.test.ts && cd .. && PYTHONPATH=src python3 -m pytest -q tests/test_harness.py`_
  - _Requirements: 4.2, 4.3_

- [x] 12. Remove dead code in `redact.py` and widen Python–TS secret parity (N3)
  - Goal: drop the unreachable branch in `_scrub()` and recognise new key formats on both sides.
  - Context: `src/coven/redact.py:78–79` nests `if lowered == "command"` inside
    `if lowered in DROP_KEYS:`, but `"command"` is not in `DROP_KEYS` (in either language), so the
    branch is dead. Current regexes miss `github_pat_`, `sk-ant-`, `AIza` and `Bearer <token>`.
  - Change: (1) delete the nested dead branch; (2) add matching patterns for `github_pat_…`,
    `sk-ant-…`, `AIza[0-9A-Za-z_-]{35}` and a tightly-scoped `Bearer <token>` pattern to both
    `src/coven/redact.py` and `server/src/redact.ts`; (3) add cases to
    `tests/fixtures/redaction_parity.json`.
  - Correction: AGENTS.md rule 4 requires the parity fixture to be **regenerated from Python**,
    not edited by hand in both suites. Keep the 400-character cap and the dropped `text` field.
    The `Bearer` regex must not redact ordinary prose (e.g. require a plausible token shape).
  - Acceptance: both parity suites pass with the new tokens; no dead branch remains.
  - Out of scope: `MAX_PAYLOAD_BYTES` and `MAX_STRING` limits.
  - _Agent: green-witch_
  - _Paths: `src/coven/redact.py`, `server/src/redact.ts`, `tests/fixtures/redaction_parity.json`, `tests/test_redact.py`, `tests/test_redaction_parity.py`, `server/test/redact.test.ts`_
  - _Verify: `PYTHONPATH=src python3 -m pytest -q tests/test_redact.py tests/test_redaction_parity.py && cd server && node --test test/redact.test.ts`_
  - _Requirements: 2.3_

## Notes

- All tasks use `green-witch` (the only witch allowed to write in a headless run, in a worktree).
- `_Paths:_` and `_Verify:_` are Coven annotations; Kiro keeps them as task details.
- `make verify` runs after every phase; Task 10's acceptance *is* `make verify`.
- The corrections above are based on HEAD `30fc1fe`; if the base moves, re-check line numbers.
