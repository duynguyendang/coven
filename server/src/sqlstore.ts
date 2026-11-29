/**
 * SQLite persistence for Coven Cloud, written for a Cloudflare Durable Object
 * (`ctx.storage.sql`) and tested in Node against `node:sqlite` through the same interface.
 *
 * Like DynamoStore, the read model lives in memory and is rebuilt from the stored events
 * when the object starts (a Durable Object is evicted when idle, so this happens often).
 * Two pieces of state are not events and are stored beside them, so an eviction does not
 * lose them: dismissals, and claim lease renewals.
 *
 * Durability rule (contract §8.2.5): an event is acknowledged only after its write succeeds.
 * `exec` throws on failure, the API answers 5xx and the relay retries.
 *
 * Not stored: heartbeats (one per run every 5 s would spend the free plan's daily row writes).
 * After a restart a run reads DISCONNECTED until its next heartbeat.
 *
 * Expiry (as DynamoStore's `COVEN_TTL_DAYS`): hydrate deletes events whose own `ts` is older
 * than `ttlDays` and does not replay them. `ttlDays` of 0 or less keeps events forever. While the object runs,
 * `pruneExpired()` does the same (the Node server calls it hourly; ingest calls it when an hour has passed).
 *
 * Snapshot: every SNAPSHOT_EVERY new events (and on shutdown) the read model, minus the events themselves, is stored in
 * `state` as `snapshot:v1` (a header) and `snapshot:v1:<n>` (parts, as a row may not be large). `hydrate()` then loads the
 * stored events without replaying them and replays only those stored after the snapshot (rowid order = arrival order).
 * A snapshot that is missing, malformed, stale or for another database is ignored and every event is replayed.
 */

import type { Json } from "./events.ts";
import type { IdemEntry } from "./idempotency.ts";
import { MemoryStore, parseTtlDays } from "./store.ts";

/** The subset of the Durable Object `SqlStorage` API this store uses. */
export interface SqlCursor {
  toArray(): Json[];
  readonly rowsWritten: number;
}
export interface Sql {
  exec(query: string, ...bindings: unknown[]): SqlCursor;
  /** Run `fn` in one transaction (one fsync); rolls back if it throws. Absent on Durable Object SQL, which commits per request. */
  transaction?<T>(fn: () => T): T;
}

const SCHEMA = [
  "CREATE TABLE IF NOT EXISTS events (event_id TEXT PRIMARY KEY, ts TEXT NOT NULL, run_id TEXT NOT NULL, seq INTEGER NOT NULL, body TEXT NOT NULL)",
  "CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
  // Replay order, and the range scan of the expiry delete (`ts < ?`).
  "CREATE INDEX IF NOT EXISTS idx_events_order ON events(ts, run_id, seq)" // SQLite appends the rowid, so ties keep arrival order,
];

/** Rows read per round trip while replaying: the read model is built row by row, never from a whole-table array. */
export const HYDRATE_BATCH = 2000;
/** New events between snapshots. */
export const SNAPSHOT_EVERY = 1000;
/** Characters per `snapshot:v1:<n>` row (a Durable Object row holds at most 2 MB, and a character can take 4 bytes). */
const SNAPSHOT_PART = 250_000;
const SNAPSHOT_KEY = "snapshot:v1";
const PRUNE_EVERY_MS = 3600_000;

export class SqlStore extends MemoryStore {
  private sql: Sql;
  private ttlDays: number;
  /** Rows per replay round trip (a field so a test can make it small). */
  protected hydrateBatch = HYDRATE_BATCH;
  private sinceSnapshot = 0;
  /** What the last `hydrate()` did: events now held, events it replayed one by one, and whether it started from a snapshot. */
  hydrated = { events: 0, replayed: 0, snapshot: false };
  private lastPrune = Date.now();

  constructor(sql: Sql, ttlDays = 30) {
    super();
    this.sql = sql;
    this.ttlDays = parseTtlDays(ttlDays);
    for (const statement of SCHEMA) this.sql.exec(statement);
    // Replayed responses survive an eviction of the object: they are kept in `state`, beside dismissals.
    this.idem.onPut = (id: string, entry: IdemEntry) => this.putState(`idem:${id}`, JSON.stringify(entry));
    this.idem.onDrop = (id: string) => { this.sql.exec("DELETE FROM state WHERE key = ?", `idem:${id}`); };
  }

  private putState(key: string, value: string): void {
    this.sql.exec("INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", key, value);
  }

  override async ingest(projectId: string, runId: string, events: Json[]): Promise<[number, number]> {
    this.ensureRun(projectId, runId, this.isCouncilBatch(events) && !this.isFlowBatch(runId, events), this.isFlowBatch(runId, events));
    let accepted = 0;
    let duplicates = 0;
    const insert = (event: Json): number => this.sql.exec(
      "INSERT OR IGNORE INTO events (event_id, ts, run_id, seq, body) VALUES (?, ?, ?, ?, ?)",
      String(event.event_id), String(event.ts || ""), String(event.run_id), Math.trunc(Number(event.seq) || 0), JSON.stringify(event),
    ).rowsWritten; // throws on failure
    // Write the whole batch first (one transaction when the adapter has one), then update the read
    // model, so a failed or rolled-back batch leaves memory no further ahead than the database.
    const outcomes: Array<[Json, number] | null> = [];
    const writeAll = (): void => {
      outcomes.length = 0;
      const seen = new Set<string>(); // a repeat inside the batch is a duplicate, as it was when each event was recorded in turn
      for (const event of events) {
        const duplicate = this.events.has(event.event_id) || seen.has(event.event_id);
        seen.add(event.event_id);
        outcomes.push(duplicate ? null : [event, insert(event)]);
      }
    };
    if (this.sql.transaction) this.sql.transaction(writeAll);
    else writeAll();
    for (const outcome of outcomes) {
      if (!outcome) { duplicates += 1; continue; }
      const [event, written] = outcome;
      this.record(event, written > 0);
      if (written > 0) accepted += 1;
      else duplicates += 1;
    }
    this.sinceSnapshot += accepted;
    if (this.sinceSnapshot >= SNAPSHOT_EVERY) this.saveSnapshot();
    if (Date.now() - this.lastPrune >= PRUNE_EVERY_MS) this.pruneExpired();
    return [accepted, duplicates];
  }

  override async dismiss(eventId: string): Promise<boolean> {
    const known = await super.dismiss(eventId);
    if (known) this.putState(`dismissed:${eventId}`, "1");
    return known;
  }

  override async renewClaim(claimId: string, member: string, leaseSeconds?: number, hostId?: string | null, process?: string | null): Promise<{ status: number; body: Json }> {
    return this.keepLease(await super.renewClaim(claimId, member, leaseSeconds, hostId, process));
  }

  /** Re-claiming a task you hold renews it in memory, without an event: store that too. */
  override async claim(input: Json): Promise<{ status: number; body: Json }> {
    const result = await super.claim(input);
    return result.body.renewed ? this.keepLease(result) : result;
  }

  private keepLease(result: { status: number; body: Json }): { status: number; body: Json } {
    const claim = result.body.claim;
    if (result.status === 200 && claim?.claim_id && claim.lease_until) this.putState(`lease:${claim.claim_id}`, String(claim.lease_until));
    return result;
  }

  /** Seeded demo events go from storage too, so a restart does not bring them back. */
  override async purgeSeeded(projectId: string): Promise<number> {
    this.sql.exec(
      "DELETE FROM events WHERE json_extract(body, '$.source') = 'seed' AND json_extract(body, '$.project_id') = ?", projectId,
    );
    this.sql.exec("DELETE FROM state WHERE key LIKE 'snapshot:%'"); // it still holds the seeded events' effects
    this.sinceSnapshot = 0;
    return super.purgeSeeded(projectId);
  }

  /** Delete events older than `ttlDays` from storage and from memory. Housekeeping: a failure is logged, never thrown. */
  pruneExpired(): number {
    this.lastPrune = Date.now();
    if (this.ttlDays <= 0) return 0;
    const cutoff = new Date(Date.now() - this.ttlDays * 86400_000).toISOString();
    try {
      const deleted = this.sql.exec("DELETE FROM events WHERE ts < ?", cutoff).rowsWritten;
      const gone = this.pruneEventsBefore(cutoff);
      for (const id of gone) this.sql.exec("DELETE FROM state WHERE key = ?", `dismissed:${id}`);
      if (deleted > 0) {
        // Deleting rows can free the highest rowid for reuse, which would put new events below a snapshot's cursor: replace the snapshot.
        this.sql.exec("DELETE FROM state WHERE key LIKE 'snapshot:%'");
        this.saveSnapshot();
      }
      return gone.length;
    } catch (error) {
      console.error(`coven cloud: event expiry failed: ${error instanceof Error ? error.message : String(error)}`);
      return 0;
    }
  }

  /** The highest rowid in `events` and the event stored there: events at or below it are what a snapshot taken now covers. */
  private lastRow(): { rowid: number; event_id: string | null } {
    const row = this.sql.exec("SELECT rowid AS id, event_id FROM events ORDER BY rowid DESC LIMIT 1").toArray()[0];
    return row ? { rowid: Number(row.id), event_id: String(row.event_id) } : { rowid: 0, event_id: null };
  }

  /**
   * Store the read model now. Called every SNAPSHOT_EVERY events, on shutdown and after a full replay. A failure is logged:
   * the next restart then replays from the previous snapshot (or from the start), which is slower, not wrong.
   */
  saveSnapshot(): boolean {
    try {
      const body = JSON.stringify(this.exportReadModel());
      const parts: string[] = [];
      for (let at = 0; at < body.length; at += SNAPSHOT_PART) parts.push(body.slice(at, at + SNAPSHOT_PART));
      const last = this.lastRow();
      const header = JSON.stringify({ v: 1, cursor: last.rowid, cursor_event: last.event_id, parts: parts.length, chars: body.length, saved_at: new Date().toISOString() });
      const write = (): void => {
        this.sql.exec("DELETE FROM state WHERE key LIKE 'snapshot:%'"); // header first: a half-written snapshot has none
        parts.forEach((part, i) => this.putState(`${SNAPSHOT_KEY}:${i}`, part));
        this.putState(SNAPSHOT_KEY, header);
      };
      if (this.sql.transaction) this.sql.transaction(write);
      else write();
      this.sinceSnapshot = 0;
      return true;
    } catch (error) {
      console.error(`coven cloud: snapshot failed: ${error instanceof Error ? error.message : String(error)}`);
      return false;
    }
  }

  /** The stored snapshot and the rowid it covers, or null when there is none or it cannot be trusted. */
  private readSnapshot(): { data: Json; cursor: number } | null {
    try {
      const head = this.sql.exec("SELECT value FROM state WHERE key = ?", SNAPSHOT_KEY).toArray()[0];
      if (!head) return null;
      const meta = JSON.parse(String(head.value));
      if (meta.v !== 1 || !Number.isInteger(meta.cursor) || !Number.isInteger(meta.parts) || meta.parts < 1 || !Number.isInteger(meta.chars)) return null;
      // The cursor must still name the same event: a copy made with VACUUM, or a rebuilt database, numbers its rows differently,
      // and trusting the cursor there would apply events twice or skip them.
      if (meta.cursor > 0) {
        const at = this.sql.exec("SELECT event_id FROM events WHERE rowid = ?", meta.cursor).toArray()[0];
        if (!at || String(at.event_id) !== meta.cursor_event) return null;
      }
      let body = "";
      for (let i = 0; i < meta.parts; i++) {
        const row = this.sql.exec("SELECT value FROM state WHERE key = ?", `${SNAPSHOT_KEY}:${i}`).toArray()[0];
        if (!row) return null;
        body += String(row.value);
      }
      if (body.length !== meta.chars) return null;
      const data = JSON.parse(body);
      return data && typeof data === "object" ? { data, cursor: meta.cursor } : null;
    } catch {
      return null; // unreadable: replay everything
    }
  }

  /** Read events in batches by rowid (arrival order) after `after`, handing each parsed event and its rowid to `each`. */
  private scanByRowid(after: number, each: (event: Json, rowid: number) => void): number {
    let seen = 0;
    let cursor = after;
    for (;;) {
      const rows = this.sql.exec("SELECT rowid AS id, body FROM events WHERE rowid > ? ORDER BY rowid LIMIT ?", cursor, this.hydrateBatch).toArray();
      for (const row of rows) {
        let event: Json;
        try { event = JSON.parse(String(row.body)); } catch { continue; } // skip an unreadable row
        each(event, Number(row.id));
        seen += 1;
      }
      if (rows.length < this.hydrateBatch) return seen;
      cursor = Number(rows[rows.length - 1].id);
    }
  }

  /** Rebuild the read model from storage. Returns the number of events now held; `hydrated.replayed` is how many of them were replayed (with a snapshot, only those stored after it). */
  async hydrate(): Promise<number> {
    if (this.ttlDays > 0) {
      const cutoff = new Date(Date.now() - this.ttlDays * 86400_000).toISOString();
      try {
        this.sql.exec("DELETE FROM events WHERE ts < ?", cutoff);
      } catch (error) {
        // Expiry is housekeeping: a failure must not stop the object from starting.
        console.error(`coven cloud: event expiry failed: ${error instanceof Error ? error.message : String(error)}`);
      }
    }
    let replayed = -1;
    let failed = false;
    const snapshot = this.readSnapshot();
    if (snapshot) {
      try {
        this.importReadModel(snapshot.data);
        // Events the snapshot covers go into memory as they are; the rest are applied as they arrived.
        this.scanByRowid(0, (event, rowid) => { if (rowid <= snapshot.cursor) this.events.set(event.event_id, event); });
        this.reconcileEvents(true);
        replayed = this.scanByRowid(snapshot.cursor, (event) => { this.record(event, false); });
        this.sinceSnapshot = replayed;
      } catch (error) {
        console.error(`coven cloud: snapshot unusable, replaying every event: ${error instanceof Error ? error.message : String(error)}`);
        this.resetReadModel();
        this.events = new Map();
        replayed = -1;
        failed = true;
      }
    }
    if (replayed < 0) replayed = this.replayAll();

    for (const row of this.sql.exec("SELECT key, value FROM state").toArray()) {
      const key = String(row.key);
      const value = String(row.value);
      if (key.startsWith("snapshot:")) continue; // the read model's own snapshot (above), not a dismissal or a lease
      if (key.startsWith("dismissed:")) await super.dismiss(key.slice("dismissed:".length));
      else if (key.startsWith("idem:")) {
        try { this.idem.load(key.slice("idem:".length), JSON.parse(value)); } catch { /* skip an unreadable row */ }
      } else if (key.startsWith("lease:")) {
        const claim = this.board.claims.get(key.slice("lease:".length));
        if (claim && !claim.released_at && value > (claim.lease_until || "")) claim.lease_until = value;
      }
    }
    this.idem.expire();
    // Without a snapshot, or with a long tail since it, the next start is quicker if one is written now.
    if (!snapshot || failed || replayed >= SNAPSHOT_EVERY) this.saveSnapshot();
    this.hydrated = { events: this.events.size, replayed, snapshot: Boolean(snapshot) && !failed };
    return this.events.size;
  }

  /** Replay every stored event in global time order. Keyset pagination over idx_events_order: each batch starts after the last
   * row of the one before. The rowid (the index's hidden last column) breaks ties, so events with the same ts, run and seq replay
   * in the order they arrived, as they did before the index existed, and the same way every time. */
  private replayAll(): number {
    // Global time order, so council proposals are seen after the claims they rely on (as DynamoStore).
    let replayed = 0;
    let after: unknown[] | null = null;
    for (;;) {
      const rows: Json[] = after
        ? this.sql.exec(
          "SELECT rowid AS id, ts, run_id, seq, body FROM events WHERE (ts, run_id, seq, rowid) > (?, ?, ?, ?) ORDER BY ts, run_id, seq, rowid LIMIT ?",
          ...after, this.hydrateBatch).toArray()
        : this.sql.exec("SELECT rowid AS id, ts, run_id, seq, body FROM events ORDER BY ts, run_id, seq, rowid LIMIT ?", this.hydrateBatch).toArray();
      for (const row of rows) {
        let event: Json;
        try { event = JSON.parse(String(row.body)); } catch { continue; } // skip an unreadable row
        this.record(event, false);
        replayed += 1;
      }
      if (rows.length < this.hydrateBatch) return replayed;
      const last = rows[rows.length - 1];
      after = [last.ts, last.run_id, last.seq, last.id];
    }
  }
}
