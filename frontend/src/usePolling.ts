import { useEffect, useState } from "react";

export const POLL_MS = 3000;
// Sequential requests: no overlap; disposal also rejects late, non-abort-aware responses.
export function usePolling<T>(
  load: (signal: AbortSignal) => Promise<T>,
  shouldPoll: (value: T) => boolean,
  enabled = true,
) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [polling, setPolling] = useState(false);
  const [version, setVersion] = useState(0);
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    setError(null);
    setLoading(true);
    setPolling(false);
    async function run() {
      try {
        const value = await load(controller.signal);
        if (controller.signal.aborted) return;
        setData(value);
        const again = shouldPoll(value);
        setPolling(again);
        if (again) timer = setTimeout(run, POLL_MS);
      } catch (err) {
        if (!controller.signal.aborted) {
          setError(err);
          setPolling(false);
        }
      } finally {
        if (!controller.signal.aborted) setLoading(false);
      }
    }
    void run();
    return () => {
      controller.abort();
      clearTimeout(timer);
    };
  }, [load, shouldPoll, enabled, version]);
  return { data, error, loading, polling, reload: () => setVersion(v => v + 1) };
}
