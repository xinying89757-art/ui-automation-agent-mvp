/**
 * Wait for a usable primitive observation to persist long enough to judge it.
 * @template {string | number | boolean} T
 * @param {() => Promise<T>} read
 * @param {{ready?: (value: T) => boolean, stableMs?: number, timeoutMs?: number,
 *          pollMs?: number, label?: string}} [options]
 */
export async function waitForStableObservation(read, {
  ready = () => true, stableMs = 600, timeoutMs = 5000, pollMs = 100,
  label = 'page observation',
} = {}) {
  const start = performance.now();
  let previous;
  let stableSince;
  while (performance.now() - start < timeoutMs) {
    const value = await read();
    const observed = performance.now();
    if (observed - start >= timeoutMs) break;
    if (!ready(value)) stableSince = undefined;
    else if (stableSince === undefined || !Object.is(value, previous)) stableSince = observed;
    else if (observed - stableSince >= stableMs) return value;
    previous = value;
    await new Promise(resolve => setTimeout(resolve, pollMs));
  }
  throw new Error(`UIA_AUTOMATION_FAILURE: ${label} did not become stable`);
}
