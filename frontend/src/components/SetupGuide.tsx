import { api } from "../api";
import { useLoad } from "../hooks";
import { href } from "../router";
import type { ConnectionStatus, Site } from "../types";

export function SetupGuide({ onImport }: { onImport: () => void }) {
  const status = useLoad<ConnectionStatus>((signal) => api<ConnectionStatus>("/api/connection?force_refresh=true", { signal, timeoutMs: 20000 }), [], (d) => (d && !(d.providers.tmdb?.ok && d.providers.moviepilot?.ok) ? 8000 : null));
  const sites = useLoad<Site[]>((signal) => api<Site[]>("/api/sites", { signal }), [], undefined, "sites");
  const p = status.data?.providers;
  const steps = [
    { key: "tmdb", title: "连接 TMDB", done: Boolean(p?.tmdb?.ok), hint: "识别片单里的影片、取海报，需要一个 TMDB API Key。", label: "去填写", href: href("/settings/services") },
    { key: "moviepilot", title: "连接 MoviePilot", done: Boolean(p?.moviepilot?.ok), hint: "挑好的资源统一交给 MoviePilot 提交下载与整理。", label: "去填写", href: href("/settings/services") },
    { key: "emby", title: "连接 Emby（可选）", done: Boolean(p?.emby?.ok), hint: "用它判断影片是否已入库；不连接时所有影片都按“缺片”处理。", label: "去填写", href: href("/settings/services") },
    { key: "sites", title: "添加站点", done: (sites.data || []).some((s) => s.enabled), hint: "寻片会在你添加的站点里搜索资源，至少添加一个。", label: "去添加", href: href("/settings/sites") },
    { key: "import", title: "导入片单", done: false, hint: "支持 TMDB 列表、Letterboxd、IMDb、MDBList 地址，或 XLSX / CSV / JSON 文件。", label: "导入片单", onClick: onImport },
  ];
  return (
    <div class="card setup-guide">
      <header class="setup-head">
        <h1 class="serif">欢迎使用电影藏馆</h1>
        <p class="muted">先完成下面几步，就可以开始寻片了。</p>
        <span class="num setup-progress">{steps.filter((s) => s.done).length} / {steps.length}</span>
      </header>
      <ol class="setup-steps">
        {steps.map((s, i) => (
          <li key={s.key} class={`setup-step${s.done ? " is-done" : ""}`}>
            <span class="setup-mark" aria-hidden="true">{s.done ? "✓" : i + 1}</span>
            <div class="setup-body"><strong>{s.title}</strong><span class="muted">{s.hint}</span></div>
            {s.done ? <span class="badge">已完成</span> : s.href ? <a class="btn btn-small" href={s.href}>{s.label}</a> : <button class="btn btn-small btn-primary" type="button" onClick={s.onClick}>{s.label}</button>}
          </li>
        ))}
      </ol>
    </div>
  );
}
