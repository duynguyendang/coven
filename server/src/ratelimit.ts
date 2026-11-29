/**
 * A cap on failed sign-ins: a source that is refused (401 or 403) too often in a minute is answered 429 until the oldest
 * failure leaves the window. Memory only, one instance per handler; shared by the Node server and the Durable Object.
 */

export const AUTH_FAIL_LIMIT = 20;
export const AUTH_FAIL_WINDOW_MS = 60_000;
const MAX_SOURCES = 10_000;

export class AuthFailureLimiter {
  private failures = new Map<string, number[]>();
  private limit: number;
  private windowMs: number;

  /** `limit` failures per `windowMs` per source; a limit of 0 or less turns the cap off. */
  constructor(limit = AUTH_FAIL_LIMIT, windowMs = AUTH_FAIL_WINDOW_MS) {
    this.limit = limit;
    this.windowMs = windowMs;
  }

  private recent(source: string, at: number): number[] {
    const kept = (this.failures.get(source) ?? []).filter((time) => at - time < this.windowMs);
    if (kept.length) this.failures.set(source, kept);
    else this.failures.delete(source);
    return kept;
  }

  /** Seconds until `source` may try again; 0 when it is not blocked. */
  retryAfter(source: string, at = Date.now()): number {
    if (this.limit <= 0) return 0;
    const kept = this.recent(source, at);
    if (kept.length <= this.limit) return 0;
    return Math.max(1, Math.ceil((kept[kept.length - this.limit - 1] + this.windowMs - at) / 1000));
  }

  /** Record one refused attempt. */
  fail(source: string, at = Date.now()): void {
    if (this.limit <= 0) return;
    const kept = this.recent(source, at);
    kept.push(at);
    this.failures.set(source, kept);
    if (this.failures.size > MAX_SOURCES) this.failures.delete(this.failures.keys().next().value as string); // the longest-quiet source
  }
}
