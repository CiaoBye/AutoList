import { useCallback, useEffect, useRef, useState } from "preact/hooks";
import { api, AUTH_EVENT, getToken, setToken } from "./api";
import { CommandPalette, OPEN_SEARCH_EVENT } from "./components/CommandPalette";
import { ConfirmHost } from "./components/ConfirmDialog";
import { ThemeMenu } from "./components/ThemeMenu";
import { ToastContext, useLoad, useStaleData } from "./hooks";
import { Complete } from "./pages/Complete";
import { Downloads } from "./pages/Downloads";
import { Films } from "./pages/Films";
import { Home } from "./pages/Home";
import { Pick } from "./pages/Pick";
import { Settings } from "./pages/Settings";
import { Timeline } from "./pages/Timeline";
import { href, useRoute, type RouteName } from "./router";
import { readTheme, switchTheme, type Theme } from "./theme";
import type { ConnectionStatus, SearchTask } from "./types";
const NAV: { name: RouteName; label: string; path: string; icon: string }[] = [
  { name: "home", label: "藏馆", path: "/", icon: "M3 10l8-6 8 6v9H3z M9 19v-5h4v5" },
  { name: "films", label: "书目", path: "/films", icon: "M4 5h14M4 11h14M4 17h14" },
  { name: "pick", label: "遴选", path: "/pick", icon: "M5 11l4 4 8-9" },
  { name: "downloads", label: "在途", path: "/downloads", icon: "M11 3v11 M6 9l5 5 5-5 M4 19h14" },
  { name: "timeline", label: "馆志", path: "/timeline", icon: "M11 6v5l3 2 M11 20a9 9 0 1 0 0-18 9 9 0 0 0 0 18z" },
  { name: "settings", label: "馆务", path: "/settings", icon: "M11 14a3 3 0 1 0 0-6 3 3 0 0 0 0 6z M11 2v3M11 17v3M2 11h3M17 11h3" },
];
const PAGE_TITLES: Record<RouteName, string> = { home: "藏馆", films: "书目", pick: "遴选", downloads: "在途", complete: "补全", timeline: "馆志", settings: "馆务", not_found: "页面不存在" };
function StatusIndicator() {
  const tasks = useLoad<SearchTask[]>((s) => api<SearchTask[]>("/api/search-tasks?limit=10", { signal: s }), [], (d) => (d?.some((t) => t.status === "running" || t.status === "queued") ? 5000 : 30000));
  const status = useLoad<ConnectionStatus>((s) => api<ConnectionStatus>("/api/connection", { signal: s, timeoutMs: 20000 }), [], () => 60000);
  const active = (tasks.data || []).filter((t) => t.status === "running" || t.status === "queued");
  const providers = Object.entries(status.data?.providers || {});
  const failing = providers.filter(([, v]) => v.configured !== false && !v.ok).length;
  const total = active.reduce((s, t) => s + (t.total || 0), 0);
  const completed = active.reduce((s, t) => s + (t.completed || 0), 0);
  const detail = providers.map(([n, v]) => `${n} ${v.ok ? "正常" : v.configured === false ? "未配置" : "异常"}`).join("，");
  const searching = active.length > 0;
  const label = searching ? `寻片中 ${completed} / ${total}` : failing ? `${failing} 项服务异常` : status.data ? "服务正常" : "服务检测中";
  const compact = searching ? `${completed}/${total}` : failing ? `${failing} 异常` : status.data ? "正常" : "检测中";
  const tone = searching ? "is-busy" : failing ? "is-bad" : status.data ? "is-ok is-quiet" : "is-quiet";
  const title = searching ? `寻片进行中${detail ? `（${detail}）` : ""}，查看寻片进度` : `${label}${detail ? `：${detail}` : ""}，打开往来`;
  return (
    <a class={`nav-status ${tone}`} href={searching ? href("/timeline", { task: active[0].id }) : href("/settings/services")} role="status" title={title} aria-label={title}>
      <span class="dot" aria-hidden="true" />
      <span class="nav-status-text nav-status-full">{label}</span>
      <span class="nav-status-text nav-status-compact" aria-hidden="true">{compact}</span>
    </a>
  );
}
function StaleBanner() {
  return useStaleData() ? <div class="stale-banner" role="status">数据刷新失败，当前显示的可能不是最新内容，正在自动重试。</div> : null;
}
function TokenGate({ onSaved, message }: { onSaved: () => void; message: string }) {
  const [value, setValue] = useState(getToken());
  return (
    <div class="gate">
      <form class="card" onSubmit={(e) => { e.preventDefault(); setToken(value); onSaved(); }}>
        <h1 class="serif" style={{ margin: 0, fontSize: "26px" }}>电影藏馆</h1>
        <p class="muted" style={{ margin: 0 }}>{message}</p>
        <label class="field"><span>访问令牌</span><input type="password" autocomplete="current-password" value={value} onInput={(e) => setValue((e.target as HTMLInputElement).value)} /></label>
        <button class="btn btn-primary" type="submit">保存并进入</button>
      </form>
    </div>
  );
}
export function App() {
  const route = useRoute();
  const [theme, setTheme] = useState<Theme>(readTheme());
  const [toast, setToast] = useState<string | null>(null);
  const [authMessage, setAuthMessage] = useState<string | null>(null);
  const [epoch, setEpoch] = useState(0);
  const toastTimer = useRef<number | undefined>(undefined);
  const show = useCallback((msg: string) => { setToast(msg); window.clearTimeout(toastTimer.current); toastTimer.current = window.setTimeout(() => setToast(null), 4000); }, []);
  useEffect(() => { document.title = `${PAGE_TITLES[route.name]} · 电影藏馆`; }, [route.name]);
  useEffect(() => {
    const onAuth = (e: Event) => setAuthMessage((e as CustomEvent<string>).detail);
    window.addEventListener(AUTH_EVENT, onAuth);
    return () => window.removeEventListener(AUTH_EVENT, onAuth);
  }, []);
  if (authMessage) return <TokenGate message={authMessage} onSaved={() => { setAuthMessage(null); setEpoch((v) => v + 1); }} />;
  const page = route.name === "home" ? <Home playlistParam={route.query.get("playlist")} />
    : route.name === "films" ? <Films route={route} />
    : route.name === "pick" ? <Pick route={route} />
    : route.name === "downloads" ? <Downloads route={route} />
    : route.name === "complete" ? <Complete route={route} />
    : route.name === "timeline" ? <Timeline route={route} />
    : route.name === "settings" ? <Settings section={route.section ?? "services"} onThemeChange={setTheme} />
    : <main class="page"><div class="card empty"><strong>页面不存在</strong><a class="btn" href={href("/")}>回到藏馆</a></div></main>;
  return (
    <ToastContext.Provider value={{ show }}>
      <div key={epoch}>
        <button class="skip-link" type="button" onClick={() => document.getElementById("main-content")?.focus()}>跳到正文</button>
        <header class="topnav">
          <a class="brand" href={href("/")}><img src="/assets/logo.svg" alt="" width="32" height="32" /><strong>AutoList</strong><span>电影藏馆</span></a>
          <nav class="nav-links" aria-label="主导航">
            {NAV.filter((n) => n.name !== "settings").map((n) => <a key={n.name} class="nav-link" href={href(n.path)} aria-current={route.name === n.name ? "page" : undefined}>{n.label}</a>)}
          </nav>
          <div class="nav-tools">
            <button class="nav-btn icon-btn" type="button" aria-label="搜索（⌘K）" title="搜索（⌘K 或 /）" onClick={() => window.dispatchEvent(new Event(OPEN_SEARCH_EVENT))}>
              <svg width="18" height="18" viewBox="0 0 22 22" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><circle cx="10" cy="10" r="6" /><path d="M15 15l5 5" /></svg>
            </button>
            <StatusIndicator />
            <ThemeMenu theme={theme} onChange={(next, origin) => switchTheme(next, origin, () => setTheme(next))} />
            <a class="nav-btn hide-mobile" href={href("/settings")} aria-current={route.name === "settings" ? "page" : undefined}>馆务</a>
          </div>
        </header>
        <StaleBanner />
        <div id="main-content" tabIndex={-1}>{page}</div>
        <nav class="tabbar" aria-label="主导航">
          {NAV.map((n) => (
            <a key={n.name} class="tab" href={href(n.path)} aria-current={route.name === n.name ? "page" : undefined}>
              <svg width="22" height="22" viewBox="0 0 22 22" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d={n.icon} /></svg>
              <span>{n.label}</span>
            </a>
          ))}
        </nav>
        <ConfirmHost />
        <CommandPalette />
        {toast ? <div class="toast" role="status" aria-live="polite">{toast}</div> : null}
      </div>
    </ToastContext.Provider>
  );
}
