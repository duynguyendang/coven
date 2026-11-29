# Coven Improve 2026-11-29 — Design

## Baseline

HEAD `30fc1fe` (2026-11-28), fork `duynguyendang/coven`. Line numbers in the original audit
drifted; this design uses the numbers verified against this HEAD.

## Components touched

- **SQLite adapter** (`server/src/sqlite.ts`): adds a statement cache and a transaction wrapper
  behind the existing `Sql` interface; `SqlStore` keeps working against Durable Object SQL.
- **Read model** (`server/src/store.ts`, `server/src/sqlstore.ts`): snapshot state in the `state`
  table, keyset replay, and periodic TTL pruning. `MemoryStore` exposes the maps that the
  snapshot serialises (`events`, `runs`, `projects`, `councils`, `board`).
- **Cloud runtimes** (`server/src/main.ts`, `server/worker/index.ts`): one Node timer for pruning,
  an equivalent eviction trigger on the Worker, and the shared auth rate limiter.
- **Host** (`src/coven/work.py`, `src/coven/host.py` → `src/coven/host/`): a single extended git
  helper with timeout and non-interactive env, then a package split with public re-exports.
- **Relay** (`src/coven/relay.py`): one pooled `httpx.Client`, locked and capped state caches.
- **API / proxy** (`server/src/handler.ts`, `server/src/app.ts`, `infra/lightsail/Caddyfile`):
  replay headers, byte-accurate body cap, sliding-window auth failures, SSE without gzip.
- **Dashboard** (`web/index.html`): password dialog, session-scoped admin token, URL cleanup,
  and cancellable polling timers.
- **CI / contract** (`Dockerfile`, `.github/workflows/ci.yml`, `pyproject.toml`, `docs/ADD.md`,
  `docs/requirements.md`, `AGENTS.md`): pinned image, linters, `/v1/stats`, truthful path list.

## Decisions

1. **Extend the existing `work._git` helper** instead of adding a parallel `run_git`; every
   network call gets an explicit timeout and `BatchMode=yes` SSH.
2. **Defer read-model mutation until after commit.** A transaction rollback must not leave
   `this.record()` effects in RAM.
3. **Keyset order is `(ts, run_id, seq, event_id)`.** The old in-memory sort had no last
   tiebreaker; the index makes ties deterministic, and the parity test pins that behaviour.
4. **Snapshot lives beside `idem:`/`dismissed:`/`lease:` keys** in `state` under `snapshot:v1`,
   with a branch in `hydrate()` that skips it while loading the other keys. Idempotency entries
   keep their own TTL and are not duplicated into the snapshot.
5. **Eviction must exist on both runtimes.** `main.ts` owns the Node interval; the Durable Object
   needs an alarm or a prune call from `hydrate()`/`ingest()`.
6. **Rate limiting belongs in shared code or both runtimes.** `app.ts` alone leaves the Worker
   exposed; behind Caddy the source IP comes from `X-Forwarded-For`.
7. **Package split preserves imports.** `src/coven/host/__init__.py` re-exports every public
   symbol; `AGENTS.md` changes `src/coven/host.py` to `src/coven/host/` in the same commit because
   `test_harness.py` asserts that every path named in `AGENTS.md` exists.
8. **Parity fixture is generated from Python.** AGENTS.md rule 4 requires it; new `Bearer`
   patterns are deliberately narrow so ordinary prose is not redacted.
9. **`/v1/stats` returns `null` for heap/RSS on Workers**, where `process.memoryUsage()` is absent.

## Failure handling

| Failure | Behaviour |
| :--- | :--- |
| SQLite ingest fails mid-batch | `ROLLBACK`; no in-memory record is applied; API returns 5xx and the relay retries |
| Snapshot is malformed or stale | ignore it and replay from the beginning |
| TTL prune fails | log and continue serving; startup is never blocked |
| Git remote stalls | timeout returns a clean failure and frees the worker slot |
| Auth failures exceed the window | `429` with `Retry-After`, counted per `X-Forwarded-For` IP |
| Dashboard re-login | prior timers are cleared before new ones are registered |
| Worker has no memory API | `/v1/stats` reports `null` for heap/RSS |

## Execution order

`1 → 5 → 6` (SQLite), `2`, `3 → 9` (dashboard), `4 → 10` (Host), `7`, `8 → 11` (API), `12`.
Run `make verify` at the end of each phase. Task 10's `_Verify:_` is `make verify` itself.
