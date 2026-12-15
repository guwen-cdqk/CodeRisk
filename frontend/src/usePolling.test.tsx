import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { POLL_MS, usePolling } from "./usePolling";
const active = (value: string) => value === "running";
beforeEach(() => vi.useFakeTimers());
afterEach(() => vi.useRealTimers());
async function flush() { await act(async () => { await Promise.resolve(); }); }

it("polls sequentially and stops on a terminal response", async () => {
  const load = vi.fn().mockResolvedValueOnce("running").mockResolvedValue("completed");
  const { result } = renderHook(() => usePolling(load, active));
  await flush();
  expect(result.current.polling).toBe(true);
  await act(async () => vi.advanceTimersByTimeAsync(POLL_MS));
  expect(result.current.data).toBe("completed");
  expect(result.current.polling).toBe(false);
  await act(async () => vi.advanceTimersByTimeAsync(POLL_MS * 4));
  expect(load).toHaveBeenCalledTimes(2);
});

it("stops on error, retains the last value and resumes only on manual reload", async () => {
  const failure = new Error("offline");
  const load = vi.fn().mockResolvedValueOnce("running").mockRejectedValueOnce(failure).mockResolvedValue("completed");
  const { result } = renderHook(() => usePolling(load, active));
  await flush();
  await act(async () => vi.advanceTimersByTimeAsync(POLL_MS));
  expect(result.current.error).toBe(failure);
  expect(result.current.data).toBe("running");
  expect(result.current.polling).toBe(false);
  await act(async () => vi.advanceTimersByTimeAsync(POLL_MS * 3));
  expect(load).toHaveBeenCalledTimes(2);
  act(() => result.current.reload());
  await flush();
  expect(result.current.data).toBe("completed");
  expect(result.current.error).toBeNull();
});

it("cancels an old request and ignores its late response after switching queries", async () => {
  let resolve!: (value: string) => void;
  let signal!: AbortSignal;
  const oldLoad = vi.fn((s: AbortSignal) => { signal = s; return new Promise<string>(r => { resolve = r; }); });
  const newLoad = vi.fn().mockResolvedValue("completed");
  const { result, rerender, unmount } = renderHook(({load}) => usePolling<string>(load, active), {initialProps:{load:oldLoad as (s: AbortSignal) => Promise<string>}});
  rerender({load:newLoad});
  expect(signal.aborted).toBe(true);
  await flush();
  await act(async () => resolve("running"));
  expect(result.current.data).toBe("completed");
  unmount();
  expect(newLoad.mock.calls[0][0].aborted).toBe(true);
});

it("never overlaps requests and removes timers when unmounted or disabled", async () => {
  let resolve!: (value: string) => void;
  const load = vi.fn(() => new Promise<string>(r => { resolve = r; }));
  const { rerender, unmount } = renderHook(({enabled}) => usePolling(load, active, enabled), {initialProps:{enabled:true}});
  await act(async () => vi.advanceTimersByTimeAsync(POLL_MS * 10));
  expect(load).toHaveBeenCalledTimes(1);
  await act(async () => resolve("running"));
  rerender({enabled:false});
  await act(async () => vi.advanceTimersByTimeAsync(POLL_MS * 10));
  expect(load).toHaveBeenCalledTimes(1);
  rerender({enabled:true});
  await act(async () => resolve("running"));
  unmount();
  await act(async () => vi.advanceTimersByTimeAsync(POLL_MS * 10));
  expect(load).toHaveBeenCalledTimes(2);
});
