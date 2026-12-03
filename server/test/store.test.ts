/** The chat-run claim rule (Board.chatClash) as the stores see it: events in, claims out, for the memory and the SQL store. */

import assert from "node:assert/strict";
import { DatabaseSync } from "node:sqlite";
import { describe, test } from "node:test";

import type { Json } from "../src/events.ts";
import { SqlStore, type Sql } from "../src/sqlstore.ts";
import { MemoryStore } from "../src/store.ts";

const T = (s: number) => new Date(Date.parse("2026-01-01T00:00:00Z") + s * 1000).toISOString();
const A = "h_0000000a";
const B = "h_0000000b";

function sqlite(): Sql {
  const db = new DatabaseSync(":memory:");
  return {
    exec(query: string, ...bindings: unknown[]) {
      const statement = db.prepare(query);
      if (/^\s*select/i.test(query)) { const rows = statement.all(...(bindings as any[])) as Json[]; return { toArray: () => rows, rowsWritten: 0 }; }
      const { changes } = statement.run(...(bindings as any[]));
      return { toArray: () => [], rowsWritten: Number(changes) };
    },
  };
}

const stores: [string, () => MemoryStore][] = [["memory", () => new MemoryStore()], ["sql", () => new SqlStore(sqlite())]];

for (const [name, make] of stores) {
  describe(`Chair lease moving hosts mid-triage (${name} store)`, () => {
    let n = 0;
    const put = async (store: MemoryStore, ts: string, type: string, member: string, payload: Json) =>
      store.ingest("p", "run_x", [{ event_id: `e_${++n}`, project_id: "p", run_id: "run_x", type, ts, member, source: "relay", payload }]);
    const online = (store: MemoryStore, s: number, host: string, member: string) =>
      put(store, T(s), "host_online", member, { host_id: host, agents: ["grey-witch"], slots: 1, running: [], process: `p_0000000${host.slice(-1)}`, runs: [] });
    const run = (store: MemoryStore, s: number, state: string, code?: string) =>
      put(store, T(s), "chat_run", "wsl-a", { ref: "chat#X", agent: "grey-witch", state, ...(code ? { code } : {}) });
    const take = (store: MemoryStore, s: number, member: string, host: string | null, leaseS = 120) =>
      put(store, T(s), "task_claimed", member, { claim_id: `clm_${member}_${s}`, task_id: "chat#X", spec: null, member, kind: "task", paths: [], ...(host ? { host_id: host } : {}), lease_until: T(s + leaseS) });
    const clash = (store: MemoryStore, s: number, member: string, host: string | null) =>
      store.board.conflict("p", { task_id: "chat#X", spec: null, member, ...(host ? { host_id: host } : {}) }, T(s));

    test("A's lease lapsed: B is refused while A is online, allowed once A is offline", async () => {
      const store = make();
      await online(store, 0, A, "wsl-a");
      await take(store, 1, "wsl-a", A);
      await run(store, 2, "working");
      assert.equal(clash(store, 10, "wsl-b", B)?.reason, "chat run working");
      await online(store, 200, A, "wsl-a"); // lease (121s) is over; A still announces
      assert.equal(store.board.active("p", T(201)).length, 0, "the lease lapsed");
      const held = clash(store, 201, "wsl-b", B);
      assert.equal(held?.reason, "chat run working");
      assert.equal(held?.held_by, "wsl-a");
      assert.equal(clash(store, 200 + 151, "wsl-b", B), null, "A silent for more than 150 s: B may take it");
    });

    test("after answered, every claim is refused inside the keep window, A's host too", async () => {
      const store = make();
      await online(store, 0, A, "wsl-a");
      await take(store, 1, "wsl-a", A, 20); // lapses before the run ends
      await run(store, 2, "working");
      await run(store, 30, "answered");
      for (const [m, h] of [["wsl-b", B], ["wsl-a", A], ["wsl-c", null]] as const) {
        assert.equal(clash(store, 31, m, h)?.reason, "chat recently answered", `${m} refused`);
        assert.equal(clash(store, 30 + 3600, m, h)?.reason, "chat recently answered", `${m} refused at exactly an hour`);
        assert.equal(clash(store, 31 + 3600, m, h), null, `${m} allowed after the window`);
      }
    });

    test("a claim without host_id is compared by member", async () => {
      const store = make();
      await online(store, 0, A, "wsl-a");
      await take(store, 1, "wsl-a", null);
      await run(store, 2, "working");
      await online(store, 200, A, "wsl-a");
      assert.equal(clash(store, 201, "wsl-a", A), null, "same member, no host_id on the claim: the same host");
      assert.equal(clash(store, 201, "wsl-b", B)?.reason, "chat run working", "another member is another host while the member's host is online");
      assert.equal(clash(store, 400, "wsl-b", B), null, "the member's host went offline");
    });

    test("a failed run lets B claim, and A's renewal keeps the claim", async () => {
      const store = make();
      await online(store, 0, A, "wsl-a");
      await take(store, 1, "wsl-a", A);
      await run(store, 2, "working");
      assert.equal(clash(store, 10, "wsl-a", A), null, "A renews its own active claim");
      await run(store, 20, "failed", "timeout");
      assert.equal(clash(store, 21, "wsl-b", B), null, "a failed run never blocks");
    });

    test("through claim(): the live claim refuses B with 409 and A renews", async () => {
      const store = make();
      const now = new Date().toISOString();
      await store.ingest("p", "run_x", [
        { event_id: "e_h", project_id: "p", run_id: "run_x", type: "host_online", ts: now, member: "wsl-a", source: "relay",
          payload: { host_id: A, agents: ["grey-witch"], slots: 1, running: [], process: "p_0000000a", runs: [] } },
      ]);
      const first = await store.claim({ project_id: "p", task_id: "chat#X", member: "wsl-a", host_id: A });
      assert.equal(first.status, 201);
      await store.ingest("p", "run_x", [{ event_id: "e_r", project_id: "p", run_id: "run_x", type: "chat_run", ts: new Date().toISOString(), member: "wsl-a", source: "relay", payload: { ref: "chat#X", agent: "grey-witch", state: "working" } }]);
      const other = await store.claim({ project_id: "p", task_id: "chat#X", member: "wsl-b", host_id: B });
      assert.equal(other.status, 409);
      assert.equal(other.body.reason, "chat run working");
      const again = await store.claim({ project_id: "p", task_id: "chat#X", member: "wsl-a", host_id: A });
      assert.equal(again.status, 200);
      assert.equal(again.body.renewed, true);
    });
  });
}
