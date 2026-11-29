/**
 * `node:sqlite` behind the `Sql` surface SqlStore uses (the same one `ctx.storage.sql` offers on
 * Cloudflare), for `COVEN_STORE=sqlite`: one database file on a persistent disk. Standard library only.
 */

import { mkdirSync } from "node:fs";
import { dirname } from "node:path";
import { DatabaseSync, type StatementSync } from "node:sqlite";

import type { Json } from "./events.ts";
import type { Sql } from "./sqlstore.ts";

/** Open (or create) the database file. WAL keeps a crash from corrupting it; FULL sync makes an acknowledged event durable. */
export function openSqlite(file: string): Sql & { close(): void } {
  if (file !== ":memory:") mkdirSync(dirname(file), { recursive: true });
  const db = new DatabaseSync(file);
  db.exec("PRAGMA journal_mode = WAL; PRAGMA synchronous = FULL; PRAGMA busy_timeout = 5000;");
  // Statements are prepared once per query text and reused.
  const statements = new Map<string, StatementSync>();
  const prepare = (query: string): StatementSync => {
    let statement = statements.get(query);
    if (!statement) { statement = db.prepare(query); statements.set(query, statement); }
    return statement;
  };
  let depth = 0;
  return {
    transaction<T>(fn: () => T): T {
      if (depth > 0) return fn(); // already inside one: join it
      db.exec("BEGIN IMMEDIATE");
      depth += 1;
      try {
        const result = fn();
        db.exec("COMMIT");
        return result;
      } catch (error) {
        try { db.exec("ROLLBACK"); } catch { /* the failed statement may already have rolled back */ }
        throw error;
      } finally {
        depth -= 1;
      }
    },
    exec(query: string, ...bindings: unknown[]) {
      const statement = prepare(query);
      if (/^\s*select/i.test(query)) {
        const rows = statement.all(...(bindings as never[])) as Json[];
        return { toArray: () => rows, rowsWritten: 0 };
      }
      const { changes } = statement.run(...(bindings as never[]));
      return { toArray: () => [], rowsWritten: Number(changes) };
    },
    close: () => { statements.clear(); db.close(); },
  };
}
