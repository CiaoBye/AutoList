import { createContext } from "preact";
import { useCallback, useContext, useEffect, useRef, useState } from "preact/hooks";
import { ApiError } from "./api";

export interface Loadable<T> {
  data: T | null;
  error: ApiError | null;
  loading: boolean;
  reload: () => Promise<void>;
}

/**
 * 读取数据并按需轮询：只有 ``pollMs`` 返回数字时才继续轮询，
 * 页面隐藏时暂停，避免没有进行中任务时持续请求。
 */
// 各页面上一次读到的数据：再次进入页面时先显示它，后台重新读取后替换，避免每次都从空白开始等接口。
// 只记最近用过的 LOADED_LIMIT 个条件（片单、筛选、搜索词、页码的组合），长时间开着也不会一直涨。
const loaded = new Map<string, unknown>();
const LOADED_LIMIT = 60;
const remember = (key: string, value: unknown) => {
  loaded.delete(key);
  loaded.set(key, value);
  while (loaded.size > LOADED_LIMIT) loaded.delete(loaded.keys().next().value as string);
};

/**
 * 读取数据并可定时刷新。给出 ``cacheKey`` 时记住上次的结果：同一个 key 再次进入时立即显示旧数据（``loading`` 仍为真，
 * 新数据到达后替换）。key 要包含决定数据内容的参数（片单、筛选、页码等）。
 */
export function useLoad<T>(
  loader: (signal: AbortSignal) => Promise<T>,
  deps: unknown[],
  pollMs?: (data: T | null) => number | null,
  cacheKey?: string,
): Loadable<T> {
  const [data, setData] = useState<T | null>(() => (cacheKey !== undefined && loaded.has(cacheKey) ? (loaded.get(cacheKey) as T) : null));
  const keyRef = useRef(cacheKey);
  keyRef.current = cacheKey;
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(true);
  const loaderRef = useRef(loader);
  loaderRef.current = loader;
  const pollRef = useRef(pollMs);
  pollRef.current = pollMs;
  const controllerRef = useRef<AbortController | null>(null);
  const [tick, setTick] = useState(0);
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
      if (controller.signal.aborted) return;
      setError(reason instanceof ApiError ? reason : new ApiError(String(reason), 0));
    } finally {
      if (!controller.signal.aborted) setLoading(false);
    }
  }, []);

  useEffect(() => {
    // 条件变了（换片单、换筛选）：有这个条件上次的结果就先显示它。
    if (keyRef.current !== undefined && loaded.has(keyRef.current)) setData(loaded.get(keyRef.current) as T);
    void reload();
    return () => controllerRef.current?.abort();
  }, deps);

  useEffect(() => {
    markFailing(failId, error !== null && data !== null);
  }, [error, data]);
  useEffect(() => () => markFailing(failId, false), []);

  useEffect(() => {
    const interval = pollRef.current?.(data) ?? null;
    if (interval === null) return;
    const timer = window.setTimeout(() => {
      // 页面在后台时不请求，只重新计时；回到前台后继续轮询。
      if (document.visibilityState === "visible") void reload();
      else setTick((value) => value + 1);
    }, interval);
    return () => window.clearTimeout(timer);
  }, [data, error, reload, tick]); // 请求失败时 data 不变，靠 error 变化重新排程，网络恢复后继续刷新。

  return { data, error, loading, reload };
}

// 已有数据却刷新失败的读取：用来在顶栏下提示“数据可能不是最新的”。恢复或页面卸载后自动移除。
const failingLoads = new Set<symbol>();
const failingListeners = new Set<() => void>();
const markFailing = (id: symbol, failing: boolean) => {
  if (failingLoads.has(id) === failing) return;
  if (failing) failingLoads.add(id);
  else failingLoads.delete(id);
  failingListeners.forEach((listener) => listener());
};

/** 是否有页面正拿着旧数据、刷新却一直失败（如断网、服务暂时不可用）。 */
export function useStaleData(): boolean {
  const [stale, setStale] = useState(failingLoads.size > 0);
  useEffect(() => {
    const update = () => setStale(failingLoads.size > 0);
    failingListeners.add(update);
    update();
    return () => {
      failingListeners.delete(update);
    };
  }, []);
  return stale;
}

export interface Toaster {
  show: (message: string) => void;
}

export const ToastContext = createContext<Toaster>({ show: () => undefined });

export const useToast = (): Toaster => useContext(ToastContext);
