const TOKEN_KEY = "autolist-access-token";
const DEFAULT_TIMEOUT_MS = 30000;
export const AUTH_EVENT = "autolist-auth-required";

export class ApiError extends Error {
  readonly status: number;
  constructor(message: string, status: number) { super(message); this.name = "ApiError"; this.status = status; }
}

export const getToken = (): string => { try { return (localStorage.getItem(TOKEN_KEY) || "").trim(); } catch { return ""; } };
export const setToken = (value: string): void => { try { const t = value.trim(); if (t) localStorage.setItem(TOKEN_KEY, t); else localStorage.removeItem(TOKEN_KEY); } catch { /* ignore */ } };
const notifyAuthRequired = (detail: string) => window.dispatchEvent(new CustomEvent<string>(AUTH_EVENT, { detail }));

const detailMessage = (detail: unknown, fallback: string): string => {
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    const msgs = detail.map((i) => (i && typeof i === "object" && "msg" in i ? String((i as { msg: unknown }).msg) : "")).filter(Boolean);
    if (msgs.length) return msgs.join("；");
  }
  return fallback;
};

export async function api<T>(path: string, options: { method?: string; body?: unknown; timeoutMs?: number; signal?: AbortSignal } = {}): Promise<T> {
  const method = (options.method || "GET").toUpperCase();
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), options.timeoutMs ?? DEFAULT_TIMEOUT_MS);
  const onAbort = () => controller.abort();
  options.signal?.addEventListener("abort", onAbort, { once: true });
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const token = getToken();
  if (token) headers["X-AutoList-Token"] = token;
  let response: Response;
  try {
    response = await fetch(path, { method, headers, body: method === "GET" ? undefined : JSON.stringify(options.body ?? {}), signal: controller.signal });
  } catch (error) {
    if (controller.signal.aborted && !options.signal?.aborted) throw new ApiError("请求超时，请检查网络后重试", 0);
    throw new ApiError(error instanceof Error ? error.message : "网络请求失败", 0);
  } finally {
    window.clearTimeout(timer);
    options.signal?.removeEventListener("abort", onAbort);
  }
  const text = await response.text();
  let data: unknown = null;
  if (text) { try { data = JSON.parse(text); } catch { data = text; } }
  if (!response.ok) {
    if (response.status === 401) notifyAuthRequired("服务已启用访问令牌，请输入 AUTOLIST_ACCESS_TOKEN。");
    const detail = data && typeof data === "object" && "detail" in data ? (data as { detail: unknown }).detail : data;
    const message = detailMessage(detail, `请求失败（HTTP ${response.status}）`);
    if (response.status === 503 && message.includes("访问令牌强度不足")) notifyAuthRequired("服务端访问令牌强度不足，请管理员更换至少 32 个字符的随机令牌。");
    throw new ApiError(message, response.status);
  }
  return data as T;
}
