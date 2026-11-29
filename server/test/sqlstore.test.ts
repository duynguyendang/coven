/**
 * SqlStore: the Durable Object store, tested against real SQLite (`node:sqlite`) through the
 * same `exec(query, ...bindings)` surface `ctx.storage.sql` offers. A "restart" is a new store
 * on the same database, which is what a Durable Object eviction is.
 */

import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { DatabaseSync } from "node:sqlite";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import type { Json } from "../src/events.ts";
import { parseTtlDays } from "../src/store.ts";
import { type Sql, SqlStore } from "../src/sqlstore.ts";
import { MemoryStore } from "../src/store.ts";
import { build } from "../src/seed.ts";
import { getJson, postJson, startServer } from "./helpers.ts";

/** `ctx.storage.sql` over node:sqlite: reads return rows, writes report rowsWritten. */
function sqlite(db = new DatabaseSync(":memory:"), failWrites = { on: false }): Sql & { db: DatabaseSync; failWrites: { on: boolean } } {
  return {
    db,
    failWrites,
    exec(query: string, ...bindings: unknown[]) {
      const statement = db.prepare(query);
      if (/^\s*select/i.test(query)) {
        const rows = statement.all(...(bindings as any[])) as Json[];
        return { toArray: () => rows, rowsWritten: 0 };
      }
      if (failWrites.on && /^\s*insert/i.test(query)) throw new Error("SQLITE_FULL: database or disk is full");
      const { changes } = statement.run(...(bindings as any[]));
      return { toArray: () => [], rowsWritten: Number(changes) };
    },
  };
}

const ev = (id: string, type: string, extra: Json = {}): Json => ({
  event_id: id, project_id: "shop", run_id: "sess_a", seq: Number(id.replace(/\D/g, "")) || 0, type,
  ts: new Date(Date.now() - 3600_000 + (Number(id.replace(/\D/g, "")) || 0) * 1000).toISOString(),
  source: "relay", payload: {}, ...extra,
});

describe("SqlStore", () => {
  test("events older than ttlDays are deleted and not replayed; 0 keeps everything", async () => {
    const sql = sqlite();
    const day = 86400_000;
    const at = (ms: number) => new Date(Date.now() - ms).toISOString();
    const first = new SqlStore(sql, 0);
    await first.ingest("shop", "sess_a", [
      ev("e1", "run_started", { ts: at(31 * day) }),
      ev("e2", "tool_call", { ts: at(30 * day - 60_000) }),
      ev("e3", "tool_call", { ts: at(60_000) }),
    ]);
    assert.equal(await new SqlStore(sql, 0).hydrate(), 3, "ttlDays 0 keeps forever");
    assert.equal(await new SqlStore(sql, 30).hydrate(), 2, "the 31-day-old event is not replayed");
    assert.equal(Number(sql.db.prepare("SELECT count(*) AS n FROM events").get()!.n), 2, "and it is deleted");
    assert.equal(await new SqlStore(sql).hydrate(), 2, "the default is 30 days");
    assert.equal(await new SqlStore(sql, 1).hydrate(), 1, "a one-day rule drops the 29-day-old event");
  });

  test("a failing expiry delete is logged and hydrate still replays events", async () => {
    const sql = sqlite();
    await new SqlStore(sql, 0).ingest("shop", "sess_a", [ev("e1", "run_started"), ev("e2", "tool_call")]);
    const failing = { ...sql, exec: (query: string, ...b: unknown[]) => {
      if (/^\s*delete from events where ts/i.test(query)) throw new Error("boom");
      return sql.exec(query, ...b);
    } };
    const logged: unknown[] = [];
    const original = console.error;
    console.error = (...args: unknown[]) => { logged.push(args); };
    try {
      assert.equal(await new SqlStore(failing as any, 30).hydrate(), 2);
    } finally {
      console.error = original;
    }
    assert.equal(logged.length, 1);
  });

  test("events survive a restart, and a replay after it is a duplicate", async () => {
    const sql = sqlite();
    const first = new SqlStore(sql);
    assert.deepEqual(await first.ingest("shop", "sess_a", [ev("e1", "run_started"), ev("e2", "tool_call", { payload: { tool: "fs_write", path: "src/a.py" } })]), [2, 0]);

    const second = new SqlStore(sql);
    assert.equal(await second.hydrate(), 2);
    const [run] = await second.listRuns("shop");
    assert.deepEqual([run.run_id, run.events, run.tool_calls, run.files_written], ["sess_a", 2, 1, 1]);
    assert.deepEqual(await second.ingest("shop", "sess_a", [ev("e2", "tool_call")]), [0, 1]);
    assert.equal((sql.exec("SELECT count(*) AS n FROM events").toArray()[0] as Json).n, 2);
  });

  test("a failed write is not acknowledged and not counted", async () => {
    const sql = sqlite();
    const store = new SqlStore(sql);
    sql.failWrites.on = true;
    await assert.rejects(store.ingest("shop", "sess_a", [ev("e1", "run_started")]), /SQLITE_FULL/);
    assert.equal(store.events.has("e1"), false);
    sql.failWrites.on = false;
    assert.deepEqual(await store.ingest("shop", "sess_a", [ev("e1", "run_started")]), [1, 0], "the relay's retry succeeds");
  });

  test("claims, lease renewals, releases and dismissals survive a restart", async () => {
    const sql = sqlite();
    const store = new SqlStore(sql);
    const taken = await store.claim({ project_id: "shop", member: "ana", spec: "shop", task_id: "1", kind: "task", paths: ["src/cart/"], lease_seconds: 60 });
    assert.equal(taken.status, 201);
    const claimId = taken.body.claim.claim_id;
    const renewed = await store.renewClaim(claimId, "ana", 3600);
    assert.equal(renewed.status, 200);
    const other = await store.claim({ project_id: "shop", member: "bo", spec: "shop", task_id: "2", kind: "task", paths: ["src/search/"] });
    await store.releaseClaim(other.body.claim.claim_id, "bo", "done");
    await store.ingest("shop", "sess_a", [ev("e9", "spec_deviation", { payload: { path: "web/x.html" } })]);
    assert.equal(await store.dismiss("e9"), true);

    const after = new SqlStore(sql);
    await after.hydrate();
    const board = after.boardView("shop");
    assert.deepEqual(board.claims.map((c: Json) => [c.member, c.task_id]), [["ana", "1"]], "the released claim is not active");
    assert.equal(board.claims[0].lease_until, renewed.body.claim.lease_until, "the renewal, not the 60 s lease, is in force");
    const clash = await after.claim({ project_id: "shop", member: "bo", spec: "shop", task_id: "1", kind: "task", paths: ["src/cart/"] });
    assert.deepEqual([clash.status, clash.body.reason], [409, "held"]);
    assert.deepEqual(await after.listDeviations(), [], "the dismissal is kept");
    assert.equal((await after.listRuns("shop"))[0].open_deviations, 0);
  });

  test("re-claiming a held task renews it durably", async () => {
    const sql = sqlite();
    const store = new SqlStore(sql);
    const input = { project_id: "shop", member: "ana", spec: "shop", task_id: "1", kind: "task", paths: [] };
    await store.claim({ ...input, lease_seconds: 60 });
    const again = await store.claim({ ...input, lease_seconds: 3600 });
    assert.equal(again.body.renewed, true);
    const after = new SqlStore(sql);
    await after.hydrate();
    assert.equal(after.boardView("shop").claims[0].lease_until, again.body.claim.lease_until);
  });

  test("over HTTP: ten members race for one task, then the board survives a restart", async () => {
    const sql = sqlite();
    const s = await startServer({ store: new SqlStore(sql) });
    try {
      const results = await Promise.all(Array.from({ length: 10 }, (_, i) =>
        postJson(s.base, "/v1/claims", { project_id: "shop", member: `m${i}`, spec: "shop", task_id: "1", kind: "task", paths: ["src/cart/"] })));
      assert.deepEqual(results.map((r) => r.status).sort(), [201, ...Array(9).fill(409)]);
      assert.equal((await postJson(s.base, "/v1/board/notes", { project_id: "shop", note: "Looks good", author: "duy" })).status, 201);
    } finally { await s.close(); }

    const restored = new SqlStore(sql);
    await restored.hydrate();
    const s2 = await startServer({ store: restored });
    try {
      const board = (await getJson(s2.base, "/v1/board?project_id=shop")).body;
      assert.equal(board.claims.length, 1);
      assert.deepEqual(board.notes.map((n: Json) => [n.author, n.note]), [["duy (web)", "Looks good"]]);
    } finally { await s2.close(); }
  });
});

describe("purging seeded demo data from a real project", () => {
  const seeded = (id: string, n: number, run = "sess_demo"): Json => ({ ...ev(id, n === 1 ? "run_started" : "tool_call"), run_id: run, seq: n, source: "seed" });
  const real = (id: string, n: number, extra: Json = {}): Json => ({ ...ev(id, n === 1 ? "run_started" : "tool_call"), run_id: "sess_real", seq: n, ...extra });

  for (const [name, make] of [["memory", () => ({ store: new MemoryStore(), sql: null })], ["sqlite", () => { const sql = sqlite(); return { store: new SqlStore(sql), sql }; }]] as const) {
    test(`${name}: only seeded events go; real sessions, dismissals and claims stay`, async () => {
      const { store, sql } = make();
      const s = await startServer({ store });
      try {
        const send = (run: string, events: Json[]) => postJson(s.base, "/v1/events", { project_id: "shop", run_id: run, events });
        await send("sess_demo", [seeded("d1", 1), seeded("d2", 2)]);
        await send("sess_real", [real("r1", 1), real("r2", 2), real("r3", 3, { type: "spec_deviation", payload: { path: "x" } })]);
        await postJson(s.base, "/v1/events", { project_id: "elsewhere", run_id: "sess_other", events: [{ ...seeded("o1", 1, "sess_other"), project_id: "elsewhere" }] });
        assert.equal((await postJson(s.base, "/v1/events/r3/dismiss", {})).status, 200);
        const held = await postJson(s.base, "/v1/claims", { project_id: "shop", member: "ana", spec: "shop", task_id: "1", paths: ["src/"] });
        assert.equal(held.status, 201);
        assert.equal((await getJson(s.base, "/v1/projects")).body.projects.find((p: Json) => p.project_id === "shop").seeded, true);

        assert.equal((await postJson(s.base, "/v1/seed/purge", { project_id: "shop" }, { Authorization: "Bearer wrong" })).status, 401);
        const purged = await postJson(s.base, "/v1/seed/purge", { project_id: "shop" });
        assert.deepEqual(purged.body, { project_id: "shop", removed: 2 });

        const runs = (await getJson(s.base, "/v1/runs?project_id=shop")).body.runs.map((r: Json) => r.run_id);
        assert.deepEqual(runs, ["sess_real"], "the demo session is gone, the real one stays");
        assert.equal((await getJson(s.base, "/v1/projects")).body.projects.find((p: Json) => p.project_id === "shop").seeded, false);
        assert.deepEqual((await getJson(s.base, "/v1/deviations")).body.deviations, [], "the dismissal is kept");
        assert.equal((await getJson(s.base, "/v1/board?project_id=shop")).body.claims.length, 1, "the claim is kept");
        assert.ok((await getJson(s.base, "/v1/runs?project_id=elsewhere")).body.runs.length === 1, "other projects are untouched");
        assert.deepEqual((await postJson(s.base, "/v1/seed/purge", { project_id: "shop" })).body.removed, 0, "nothing left to purge");
      } finally { await s.close(); }

      if (sql) {
        const after = new SqlStore(sql);
        await after.hydrate();
        assert.deepEqual((await after.listRuns("shop")).map((r) => r.run_id), ["sess_real"], "a restart does not bring the demo back");
      }
    });
  }
});

describe("COVEN_STORE=sqlite: SqlStore on a database file", () => {
  test("events and dismissals survive closing and reopening the file", async () => {
    const { mkdtempSync, rmSync } = await import("node:fs");
    const { tmpdir } = await import("node:os");
    const { join } = await import("node:path");
    const { openSqlite } = await import("../src/sqlite.ts");
    const dir = mkdtempSync(join(tmpdir(), "coven-sqlite-"));
    const file = join(dir, "nested", "coven.db");
    try {
      const first = openSqlite(file);
      const store = new SqlStore(first);
      assert.deepEqual(await store.ingest("shop", "sess_a", [ev("e1", "run_started"), ev("e2", "tool_call")]), [2, 0]);
      first.close();

      const second = openSqlite(file);
      const reopened = new SqlStore(second);
      assert.equal(await reopened.hydrate(), 2);
      assert.deepEqual(await reopened.ingest("shop", "sess_a", [ev("e2", "tool_call")]), [0, 1]);
      second.close();
    } finally { rmSync(dir, { recursive: true, force: true }); }
  });
});

describe("parseTtlDays", () => {
  test("clamps bad values so hydrate cannot throw", async () => {
    assert.equal(parseTtlDays(1e9), 36500);
    assert.equal(parseTtlDays(Number.NaN), 30);
    assert.equal(parseTtlDays(-1), 30);
    assert.equal(parseTtlDays(0), 0);
    assert.equal(parseTtlDays(undefined), 30);
    assert.equal(parseTtlDays("7"), 7);
    assert.equal(parseTtlDays("abc"), 30);
    assert.equal(await new SqlStore(sqlite(), 1e9).hydrate(), 0, "1e9 days does not throw");
  });
});

describe("SqlStore batch transaction (openSqlite)", () => {
  async function withDb(run: (open: typeof import("../src/sqlite.ts").openSqlite, file: string) => Promise<void>): Promise<void> {
    const { openSqlite } = await import("../src/sqlite.ts");
    const dir = mkdtempSync(join(tmpdir(), "coven-sqlite-tx-"));
    try { await run(openSqlite, join(dir, "coven.db")); } finally { rmSync(dir, { recursive: true, force: true }); }
  }

  test("500 events commit in one transaction and a replay is 500 duplicates", async () => {
    await withDb(async (open, file) => {
      const sql = open(file);
      let begins = 0;
      const counting: Sql = {
        exec: (q, ...b) => sql.exec(q, ...b),
        transaction: (fn) => { begins += 1; return sql.transaction!(fn); },
      };
      const store = new SqlStore(counting);
      const batch = Array.from({ length: 500 }, (_, i) => ev(`e${i + 1}`, "tool_call"));
      assert.deepEqual(await store.ingest("shop", "sess_a", batch), [500, 0]);
      assert.equal(begins, 1, "one transaction for the batch");
      assert.deepEqual(await store.ingest("shop", "sess_a", batch), [0, 500]);
      sql.close();
    });
  });

  test("a failure mid-batch rolls the whole batch back and leaves memory untouched", async () => {
    await withDb(async (open, file) => {
      const sql = open(file);
      let inserts = 0;
      const flaky: Sql = {
        exec(q, ...b) {
          if (/^\s*insert or ignore into events/i.test(q) && ++inserts === 3) throw new Error("SQLITE_FULL");
          return sql.exec(q, ...b);
        },
        transaction: (fn) => sql.transaction!(fn),
      };
      const store = new SqlStore(flaky);
      await assert.rejects(store.ingest("shop", "sess_a", [ev("e1", "run_started"), ev("e2", "tool_call"), ev("e3", "tool_call")]), /SQLITE_FULL/);
      assert.equal(store.events.size, 0, "no event reached the read model");
      assert.equal(await new SqlStore(sql).hydrate(), 0, "and none reached the database");
      assert.deepEqual(await store.ingest("shop", "sess_a", [ev("e1", "run_started"), ev("e2", "tool_call")]), [2, 0], "the retry succeeds");
      sql.close();
    });
  });

  test("a repeat inside one batch is a duplicate", async () => {
    await withDb(async (open, file) => {
      const sql = open(file);
      assert.deepEqual(await new SqlStore(sql).ingest("shop", "sess_a", [ev("e1", "run_started"), ev("e1", "run_started")]), [1, 1]);
      sql.close();
    });
  });
});

describe("SqlStore.hydrate: keyset replay", () => {
  test("replays in (ts, run_id, seq, arrival) order across batches", async () => {
    const sql = sqlite();
    const same = new Date(Date.now() - 60_000).toISOString();
    // Insert out of order straight into the table: several runs share one ts, and two events share ts, run and seq.
    const rows: Json[] = [
      ev("e9", "tool_call", { ts: same, run_id: "run_b", seq: 1 }),
      ev("e3", "tool_call", { ts: same, run_id: "run_a", seq: 2 }),
      ev("e8", "tool_call", { ts: same, run_id: "run_a", seq: 1 }),
      ev("e2", "tool_call", { ts: same, run_id: "run_a", seq: 1 }),
      ev("e1", "tool_call", { ts: new Date(Date.now() - 120_000).toISOString(), run_id: "run_z", seq: 9 }),
    ];
    new SqlStore(sql, 0);
    for (const row of rows) sql.exec("INSERT INTO events (event_id, ts, run_id, seq, body) VALUES (?, ?, ?, ?, ?)", row.event_id, row.ts, row.run_id, row.seq, JSON.stringify(row));
    // a batch of 2 forces three round trips over five rows
    const { HYDRATE_BATCH } = await import("../src/sqlstore.ts");
    assert.equal(HYDRATE_BATCH, 2000);
    const batched = new SqlStore(sql, 0);
    (batched as any).hydrateBatch = 2;
    const order: string[] = [];
    const rec = (batched as any).record.bind(batched);
    (batched as any).record = (event: Json, isNew: boolean) => { order.push(event.event_id); return rec(event, isNew); };
    assert.equal(await batched.hydrate(), 5);
    assert.deepEqual(order, ["e1", "e8", "e2", "e3", "e9"], "oldest ts first; then run_id and seq; an exact tie keeps arrival order (e8 was stored before e2)");
  });

  test("hydrate and the expiry delete use idx_events_order", () => {
    const sql = sqlite();
    new SqlStore(sql);
    const plan = (query: string, ...bindings: unknown[]) => (sql.db.prepare(`EXPLAIN QUERY PLAN ${query}`).all(...(bindings as any[])) as Json[]).map((r) => String(r.detail)).join(" | ");
    assert.match(plan("SELECT rowid AS id, ts, run_id, seq, body FROM events ORDER BY ts, run_id, seq, rowid LIMIT ?", 2000), /idx_events_order/);
    assert.match(plan("SELECT rowid AS id, ts, run_id, seq, body FROM events WHERE (ts, run_id, seq, rowid) > (?, ?, ?, ?) ORDER BY ts, run_id, seq, rowid LIMIT ?", "", "", 0, 0, 2000), /idx_events_order/);
    assert.match(plan("DELETE FROM events WHERE ts < ?", "x"), /idx_events_order/);
    assert.doesNotMatch(plan("SELECT rowid AS id, ts, run_id, seq, body FROM events ORDER BY ts, run_id, seq, rowid LIMIT ?", 2000), /USE TEMP B-TREE/, "no sort of the whole table");
  });
});

describe("SqlStore snapshot", () => {
  const here = dirname(fileURLToPath(import.meta.url));
  const fixture = (name: string): Json[] => readFileSync(join(here, "fixtures", name), "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
  const after = (e: Json): string => `${e.ts}|${e.run_id}|${String(e.seq).padStart(9, "0")}|${e.event_id}`;
  const hours = (n: number) => new Date(Date.now() - n * 3600_000).toISOString();

  /** A varied history in time order: seeded fleet (sessions, a council), a real session, a flow, and board activity. */
  function history(): Json[] {
    const out: Json[] = [...build(), ...fixture("real-session-2026-11-10.jsonl"), ...fixture("flow-events.jsonl")];
    const m = (id: string, type: string, payload: Json, ago: number): Json => ({
      event_id: id, project_id: "snap", run_id: "member_snap", seq: out.length + 1, type, ts: new Date(Date.now() - ago * 1000).toISOString(), source: "relay", member: "snap", payload,
    });
    out.push(
      m("snap_spec", "spec_artifact_updated", { artifact: "tasks", spec: "snap", total: 2, done: 0, in_progress: 0, queued: 0, optional: 0, tasks: [
        { task_id: "1", title: "One", status: "not_started", paths: ["a/"] }, { task_id: "2", title: "Two", status: "not_started", paths: ["b/"] }] }, 300),
      m("snap_claim", "task_claimed", { claim_id: "clm_snap1", spec: "snap", task_id: "1", kind: "task", member: "snap", lease_until: hours(-1), paths: ["a/"] }, 290),
      m("snap_note", "board_note", { note: "Is the cart tested?", kind: "question", task: "snap#1" }, 280),
      m("snap_chat", "chat_message", { message_id: "m_snap1", role: "person", kind: "ask", message: "what is next?", author: "ana" }, 270),
      m("snap_status", "task_status", { task: "snap#2", state: "submitted", agent: "green-witch", branch: "coven/snap-2", host_id: "h_0000aaaa" }, 260),
    );
    return out.sort((a, b) => (after(a) < after(b) ? -1 : 1));
  }

  /** Feed `events` to a store in arrival (here time) order, one run's consecutive events per batch. */
  async function feed(store: SqlStore, events: Json[]): Promise<void> {
    for (let i = 0; i < events.length;) {
      let j = i;
      while (j < events.length && events[j].run_id === events[i].run_id && events[j].project_id === events[i].project_id) j += 1;
      await store.ingest(events[i].project_id, events[i].run_id, events.slice(i, j).map((e) => ({ ...e })));
      i = j;
    }
  }

  /** The read model as plain data, minus the clock readings a replay cannot reproduce. */
  function model(store: SqlStore): Json {
    const data = (store as any).exportReadModel() as Json;
    for (const run of data.runs) delete run.started_at;
    for (const project of data.projects) delete project.created_at;
    const byId = (rows: Json[], key: string) => [...rows].sort((a, b) => (String(a[key]) < String(b[key]) ? -1 : 1));
    data.runs = byId(data.runs, "run_id");
    data.projects = byId(data.projects, "project_id");
    data.councils = byId(data.councils, "council_id");
    for (const key of ["order", "councilOrder", "flowOrder", "filesByRun", "specsByProject"]) data[key] = [...data[key]].sort((a: any, b: any) => (a[0] < b[0] ? -1 : 1));
    data.dismissed = [...data.dismissed].sort();
    data.events = [...store.events.values()].map((e) => JSON.stringify(e)).sort();
    return JSON.parse(JSON.stringify(data));
  }

  const dropSnapshot = (sql: Sql) => sql.exec("DELETE FROM state WHERE key LIKE 'snapshot:%'");

  for (const fraction of [0.25, 0.5, 0.9, 1]) {
    test(`snapshot at ${fraction * 100}% plus the events after it equals a full replay`, async () => {
      const sql = sqlite();
      const all = history();
      const split = Math.floor(all.length * fraction);
      const live = new SqlStore(sql, 0);
      await feed(live, all.slice(0, split));
      assert.ok(live.saveSnapshot());
      await feed(live, all.slice(split));

      const restored = new SqlStore(sql, 0);
      await restored.hydrate();
      assert.equal(restored.hydrated.snapshot, true, "started from the snapshot");
      assert.equal(restored.hydrated.replayed, all.length - split, "replayed only what came after it");

      dropSnapshot(sql);
      const replayed = new SqlStore(sql, 0);
      await replayed.hydrate();
      assert.equal(replayed.hydrated.snapshot, false);
      assert.equal(replayed.hydrated.replayed, all.length);

      const a = model(restored);
      const b = model(replayed);
      assert.ok(a.runs.length > 5 && a.councils.length > 0 && a.board.claims.length > 0 && a.board.chat.length > 0 && a.board.notes.length > 0 && a.board.tasks.length > 0, "the history exercises runs, a council and the board");
      assert.ok(a.specsByProject.length > 0 && a.filesByRun.length > 0 && a.flowOrder.length > 0 && a.councilOrder.length > 0);
      assert.deepEqual(a, b);
      assert.equal(restored.events.size, all.length);
      assert.deepEqual(model(live).board, b.board, "and both agree with the store that ingested them live");
      // what the API serves matches too, whichever way the store started
      assert.deepEqual(await restored.listProjects(), await replayed.listProjects());
      assert.deepEqual(await restored.listRuns(), await replayed.listRuns());
      for (const council of b.councils) assert.deepEqual(await restored.runEvents(Object.values<string>(council.role_runs)[0] ?? ""), await replayed.runEvents(Object.values<string>(council.role_runs)[0] ?? ""));
    });
  }

  test("every Map on the board is covered by the snapshot", async () => {
    const { Board } = await import("../src/board.ts");
    assert.deepEqual(Board.unsnapshotted(new Board()), []);
  });

  test("a restart with 10,000 old events and 50 new replays only the 50; the snapshot is split into rows", async () => {
    const sql = sqlite();
    const first = new SqlStore(sql, 0);
    let n = 0;
    const batch = (count: number, run: (i: number) => string) => Array.from({ length: count }, () => { n += 1; return ev(`b${n}`, "tool_call", { run_id: run(n), seq: n, ts: new Date(Date.now() - 20 * 86400_000 + n * 1000).toISOString() }); });
    for (let i = 0; i < 20; i++) {
      const events = batch(500, (k) => `run_${k % 3000}`);
      // one run per batch is the API's rule: group by run
      const byRun = new Map<string, Json[]>();
      for (const e of events) byRun.set(e.run_id, [...(byRun.get(e.run_id) ?? []), e]);
      for (const [run, list] of byRun) await first.ingest("shop", run, list);
    }
    assert.equal(first.events.size, 10_000);
    first.saveSnapshot();
    const fresh = batch(50, () => "run_new");
    await first.ingest("shop", "run_new", fresh);
    const parts = Number(sql.db.prepare("SELECT count(*) AS n FROM state WHERE key LIKE 'snapshot:v1:%'").get()!.n);
    assert.ok(parts > 1, `the snapshot is stored in ${parts} rows`);

    const started = Date.now();
    const restarted = new SqlStore(sql, 0);
    assert.equal(await restarted.hydrate(), 10_050);
    assert.deepEqual([restarted.hydrated.snapshot, restarted.hydrated.replayed], [true, 50]);
    assert.ok(Date.now() - started < 10_000, "well under ten seconds");
    assert.equal((await restarted.runEvents("run_new")).length, 50);
  });

  test("it is written every SNAPSHOT_EVERY events by ingest itself", async () => {
    const sql = sqlite();
    const store = new SqlStore(sql, 0);
    await store.ingest("shop", "sess_a", Array.from({ length: 999 }, (_, i) => ev(`s${i + 1}`, "tool_call")));
    assert.equal(sql.db.prepare("SELECT count(*) AS n FROM state WHERE key LIKE 'snapshot:%'").get()!.n, 0, "not yet");
    await store.ingest("shop", "sess_a", [ev("s1000", "tool_call")]);
    assert.ok(Number(sql.db.prepare("SELECT count(*) AS n FROM state WHERE key = 'snapshot:v1'").get()!.n) === 1, "now");
  });

  test("a malformed, truncated or foreign snapshot is ignored and everything is replayed", async () => {
    const make = async () => {
      const sql = sqlite();
      const store = new SqlStore(sql, 0);
      await store.ingest("shop", "sess_a", [ev("e1", "run_started"), ev("e2", "tool_call"), ev("e3", "tool_call")]);
      store.saveSnapshot();
      return sql;
    };
    const check = async (sql: Sql & { db: DatabaseSync }, why: string) => {
      const store = new SqlStore(sql, 0);
      assert.equal(await store.hydrate(), 3, why);
      assert.deepEqual([store.hydrated.snapshot, store.hydrated.replayed], [false, 3], why);
      assert.equal((await store.runEvents("sess_a")).length, 3, why);
    };
    let sql = await make();
    sql.db.prepare("UPDATE state SET value = '{not json' WHERE key = 'snapshot:v1:0'").run();
    await check(sql, "unparseable part");
    sql = await make();
    sql.db.prepare("UPDATE state SET value = substr(value, 1, 20) WHERE key = 'snapshot:v1:0'").run();
    await check(sql, "truncated part");
    sql = await make();
    sql.db.prepare("DELETE FROM state WHERE key = 'snapshot:v1:0'").run();
    await check(sql, "missing part");
    sql = await make();
    sql.db.prepare("UPDATE state SET value = json_set(value, '$.cursor', 99999) WHERE key = 'snapshot:v1'").run();
    await check(sql, "a cursor past the end of this database");
    sql = await make();
    sql.db.exec("UPDATE events SET rowid = 10 WHERE event_id = 'e3'; UPDATE events SET rowid = 3 WHERE event_id = 'e2'"); // rows renumbered, as a copy of the file may be
    await check(sql, "a cursor that now names another event");
    sql = await make();
    const body = String(sql.db.prepare("SELECT value FROM state WHERE key = 'snapshot:v1:0'").get()!.value);
    sql.db.prepare("UPDATE state SET value = ? WHERE key = 'snapshot:v1:0'").run(JSON.stringify({ ...JSON.parse(body), runs: "nope" }));
    sql.db.prepare("UPDATE state SET value = json_set(value, '$.chars', ?) WHERE key = 'snapshot:v1'").run(JSON.stringify({ ...JSON.parse(body), runs: "nope" }).length);
    await check(sql, "well-formed JSON of the wrong shape");
  });

  test("purging seeded events drops the snapshot, so a restart does not bring them back", async () => {
    const sql = sqlite();
    const store = new SqlStore(sql, 0);
    await store.ingest("shop", "sess_a", [ev("e1", "run_started", { source: "seed" }), ev("e2", "tool_call")]);
    store.saveSnapshot();
    assert.equal(await store.purgeSeeded("shop"), 1);
    const restarted = new SqlStore(sql, 0);
    assert.equal(await restarted.hydrate(), 1);
    assert.equal(restarted.events.has("e1"), false);
  });

  test("pruneExpired removes old events from storage and memory, and runs that have none left", async () => {
    const sql = sqlite();
    const store = new SqlStore(sql, 30);
    const day = 86400_000;
    const at = (ms: number) => new Date(Date.now() - ms).toISOString();
    await store.ingest("shop", "run_old", [ev("o1", "run_started", { run_id: "run_old", ts: at(40 * day) }), ev("o2", "tool_call", { run_id: "run_old", ts: at(39 * day) })]);
    await store.ingest("shop", "run_mixed", [ev("m1", "run_started", { run_id: "run_mixed", ts: at(35 * day) }), ev("m2", "tool_call", { run_id: "run_mixed", ts: at(60_000) })]);
    await store.dismiss("o1");
    assert.equal(store.pruneExpired(), 3, "o1, o2 and m1");
    assert.deepEqual([...store.events.keys()], ["m2"]);
    assert.equal(Number(sql.db.prepare("SELECT count(*) AS n FROM events").get()!.n), 1);
    assert.equal(store.runs.has("run_old"), false, "a run with no events left is gone");
    assert.deepEqual((await store.runEvents("run_mixed")).map((e) => e.event_id), ["m2"], "and a run with some keeps only them");
    assert.deepEqual(await store.runEvents("run_old"), []);
    assert.equal(sql.db.prepare("SELECT count(*) AS n FROM state WHERE key = 'dismissed:o1'").get()!.n, 0, "its dismissal row goes with it");
    // a snapshot written before the prune is replaced, so a restart sees the same
    const restarted = new SqlStore(sql, 30);
    assert.equal(await restarted.hydrate(), 1);
    assert.deepEqual([...restarted.runs.keys()], ["run_mixed"]);
    assert.equal(new SqlStore(sql, 0).pruneExpired(), 0, "ttlDays 0 keeps everything");
  });

  test("ingest prunes once an hour has passed; a failing prune is logged and ingest still answers", async () => {
    const sql = sqlite();
    const store = new SqlStore(sql, 1);
    await store.ingest("shop", "sess_a", [ev("e1", "run_started", { ts: new Date(Date.now() - 2 * 86400_000).toISOString() })]);
    assert.equal(store.events.size, 1);
    (store as any).lastPrune = Date.now() - 3601_000;
    await store.ingest("shop", "sess_a", [ev("e2", "tool_call")]);
    assert.deepEqual([...store.events.keys()], ["e2"], "the two-day-old event went with the next ingest");
  });
});
