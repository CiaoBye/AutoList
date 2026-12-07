import { createContext } from "preact";
import { useCallback, useContext, useEffect, useRef, useState } from "preact/hooks";
import { ApiError } from "./api";

export interface Loadable<T> { data: T | null; error: ApiError | null; loading: boolean; reload: () => Promise<void>; }
export interface Toaster { show: (message: string) => void; }
export const ToastContext = createContext<Toaster>({ show: () => undefined });
export const useToast = (): Toaster => useContext(ToastContext);

const loaded = new Map<string, unknown>();
const LOADED_LIMIT = 60;
const remember = (key: string, value: unknown) => {
  loaded.delete(key);
  loaded.set(key, value);
  while (loaded.size > LOADED_LIMIT) loaded.delete(loaded.keys().next().value as string);
};

const failingLoads = new Set<symbol>();
const failingListeners = new Set<() => void>();
const markFailing = (id: symbol, failing: boolean) => {
  if (failingLoads.has(id) === failing) return;
  if (failing) failingLoads.add(id); else failingLoads.delete(id);
  failingListeners.forEach((l) => l());
};

export function useLoad<T>(loader: (signal: AbortSignal) => Promise<T>, deps: unknown[], pollMs?: (data: T | null) => number | null, cacheKey?: string): Loadable<T> {
  const [data, setData] = useState<T | null>(() => (cacheKey !== undefined && loaded.has(cacheKey) ? (loaded.get(cacheKey) as T) : null));
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(true);
  const [tick, setTick] = useState(0);
  const keyRef = useRef(cacheKey); keyRef.current = cacheKey;
  const loaderRef = useRef(loader); loaderRef.current = loader;
  const pollRef = useRef(pollMs); pollRef.current = pollMs;
  const controllerRef = useRef<AbortController | null>(null);
  const failId = useRef(Symbol("load")).current;

  const reload = useCallback(async () => {
    controllerRef.current?.abort();
    const controller = new AbortController();
    controllerRef.current = controller;
    setLoading(true);
    try {
      const next = await loaderRef.current(controller.signal);
      if (controller.signal.aborted) return;
      if (keyRef.current !== undefined) remember(keyRef.current, next);
      setData(next);
      setError(null);
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason instanceof ApiError ? reason : new ApiError(String(reason), 0));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (keyRef.current !== undefined && loaded.has(keyRef.current)) setData(loaded.get(keyRef.current) as T);
    void reload();
    return () => controllerRef.current?.abort();
  }, deps);
  useEffect(() => { markFailing(failId, error !== null && data !== null); }, [error, data]);
  useEffect(() => () => markFailing(failId, false), []);
  useEffect(() => {
    const interval = pollRef.current?.(data) ?? null;
    if (interval === null) return;
    const timer = window.setTimeout(() => { if (document.visibilityState === "visible") void reload(); else setTick((v) => v + 1); }, interval);
    return () => window.clearTimeout(timer);
  }, [data, error, reload, tick]);

  return { data, error, loading, reload };
}

export function useStaleData(): boolean {
  const [stale, setStale] = useState(failingLoads.size > 0);
  useEffect(() => {
    const update = () => setStale(failingLoads.size > 0);
    failingListeners.add(update);
    update();
    return () => { failingListeners.delete(update); };
  }, []);
  return stale;
}

export function useAction() {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const run = async <T,>(action: () => Promise<T>, success: string | ((result: T) => string), after?: () => Promise<unknown> | void) => {
    setBusy(true);
    try {
      const result = await action();
      toast.show(typeof success === "function" ? success(result) : success);
      await after?.();
      return true;
    } catch (error) {
      toast.show(error instanceof ApiError ? error.message : "操作失败");
      return false;
    } finally {
      setBusy(false);
    }
  };
  return { busy, run };
}

export function useDirtyGuard(dirty: boolean) {
  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);
}

export function useEscClose(onClose: () => void, lockScroll = false, deps: unknown[] = []) {
  const ref = useRef(onClose); ref.current = onClose;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape" && !document.querySelector(".confirm-dialog[open]")) ref.current(); };
    document.addEventListener("keydown", onKey);
    const prev = lockScroll ? document.body.style.overflow : "";
    if (lockScroll) document.body.style.overflow = "hidden";
    return () => { document.removeEventListener("keydown", onKey); if (lockScroll) document.body.style.overflow = prev; };
  }, deps);
}

export const storageGet = (key: string, session = false): string | null => {
  try { return (session ? window.sessionStorage : window.localStorage).getItem(key); } catch { return null; }
};
export const storageSet = (key: string, val: string | null, session = false): void => {
  try { const s = session ? window.sessionStorage : window.localStorage; if (val === null) s.removeItem(key); else s.setItem(key, val); } catch { /* ignore */ }
};
